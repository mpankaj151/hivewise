"""Test support for the git store, shared by its test modules (ruling PF-4); not used by the
store itself.

`_HAND_LEFT` plants each entry a git run by hand leaves in a `.git`, which the allowlist
(ruling M5b2-R10-1) must refuse, and `_BARE_HAND_LEFT` each one a remote's bare repository
must refuse (`_bare` makes one as the adapter does); `_LEFTOVERS` lists what a killed git
leaves, which the store must clear. `CrashingGit` stands in for a process killed at a chosen
git call. `_held` asks whether a text survives anywhere in a store's repositories, in any of
the forms `_forms` gives, and `_remote_held` the same of a remote's. `_fast` stubs the syncs for
the suites that run with a remote (decision 30).
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import stat
import zlib
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

import hivewise_git.git
import hivewise_git.repos
import hivewise_git.store
from hivewise_git.git import Done, Git
from hivewise_git.repos import JOURNAL, LOCAL, MAIN, PACK_FILE, SECRET

if TYPE_CHECKING:
    import pytest

    from hivewise_core.models import Embedder
    from hivewise_core.store import Clock
    from hivewise_git.store import GitStore

Plant = Callable[[Git, Path, str], Path]


def _no_sync(target: object, *, follow: bool = False) -> None:
    """`hivewise_git.repos.durable` as a no-op, for the contract suites' and the matrix's store
    fixtures only (ruling PF-3); never in a test of durability or crash recovery."""


def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """For the contract suites' and the matrix's fixtures with a remote only (decision 30,
    ruling M5b2b-R0-1), through `monkeypatch`: `durable` a no-op, in `hivewise_git.repos` and
    in `hivewise_git.store`, which imports it by name (ruling PF-10), and every git run with
    `core.fsync=none` in place of `core.fsync=all`. Never in a test of durability, ordering or
    crash recovery."""
    monkeypatch.setattr(hivewise_git.repos, "durable", _no_sync)
    monkeypatch.setattr(hivewise_git.store, "durable", _no_sync)
    options = tuple(
        "core.fsync=none" if option == "core.fsync=all" else option
        for option in hivewise_git.git.GIT_OPTIONS
    )
    monkeypatch.setattr(hivewise_git.git, "GIT_OPTIONS", options)


def _secret_of(root: Path) -> str:
    """The text of the store's `local/secret`."""
    __tracebackhide__ = True
    return (root / SECRET).read_text()


def _clones(
    tmp_path: Path, embedder: Embedder, clock: Clock, count: int = 2, **kw: Any
) -> list[GitStore]:
    """`count` stores on one remote: `tmp_path / "remote"` (made 0700), and for clone `i` the
    relative link `tmp_path / f"remote-{i}"` to it (so a copy made with `symlinks=True` points
    at its own remote) and the store `tmp_path / f"kb-{i}"` opened with that link as its
    remote. The first seeds the remote; each later one clones it with the first's secret."""
    remote = tmp_path / "remote"
    remote.mkdir(mode=0o700)
    remote.chmod(0o700)
    stores: list[GitStore] = []
    try:
        for i in range(count):
            os.symlink("remote", tmp_path / f"remote-{i}")
            secret = None if i == 0 else _secret_of(tmp_path / "kb-0")
            stores.append(
                hivewise_git.store.GitStore(
                    tmp_path / f"kb-{i}",
                    embedder,
                    clock=clock,
                    remote=tmp_path / f"remote-{i}",
                    clone_secret=secret,
                    **kw,
                )
            )
    except BaseException:
        for store in stores:
            store.close()
        raise
    return stores


@contextmanager
def _offline(tmp_path: Path, index: int) -> Iterator[None]:
    """Clone `index` of `_clones` without its remote for the block: its link removed, then
    made again after, relative as before, while the other clones keep theirs."""
    link = tmp_path / f"remote-{index}"
    os.unlink(link)
    try:
        yield
    finally:
        os.symlink("remote", link)


@contextmanager
def _contract_store(
    tmp_path: Path,
    embedder: Embedder,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    remote: bool,
) -> Iterator[GitStore]:
    """A store at `tmp_path / "kb"` for a contract suite or the matrix (ruling PF-6), with the
    syncs stubbed (`_fast`, decision 30) and, when `remote`, its remote at `tmp_path /
    "remote"` (made 0700); closed when the block ends, however it ends."""
    _fast(monkeypatch)
    target: Path | None = None
    if remote:
        target = tmp_path / "remote"
        target.mkdir(mode=0o700)
        target.chmod(0o700)
    store = hivewise_git.store.GitStore(tmp_path / "kb", embedder, clock=clock, remote=target)
    try:
        yield store
    finally:
        store.close()


def _root(tmp_path: Path, name: str = "kb") -> Path:
    """A store's root holding only its `local/` directory (0700)."""
    root = tmp_path / name
    root.mkdir()
    (root / LOCAL).mkdir(mode=0o700)
    return root


def _head(git: Git, repo: Path) -> str | None:
    """The repository's `main`; None when it is unborn."""
    done = git.run(repo, "rev-parse", "-q", "--verify", MAIN, ok=(0, 1))
    return done.stdout.decode().strip() or None


def _commits(git: Git, repo: Path) -> list[str]:
    """Every commit reachable from `main`, newest first."""
    if _head(git, repo) is None:
        return []
    return git.run(repo, "rev-list", MAIN).stdout.decode().split()


def _message(git: Git, repo: Path, commit: str) -> str:
    """A commit's message: its text after the first blank line."""
    text = git.run(repo, "cat-file", "commit", commit).stdout.decode()
    return text.split("\n\n", 1)[1]


def _refs(git: Git, repo: Path) -> list[str]:
    """Every ref's name, as `for-each-ref` lists them."""
    return git.run(repo, "for-each-ref", "--format=%(refname)").stdout.decode().split()


def _journal(root: Path) -> dict[str, Any]:
    """The store's journal, as it stands on disk."""
    loaded: dict[str, Any] = json.loads((root / JOURNAL).read_text())
    return loaded


def _main_of(repo: Path) -> str:
    """The branch tip, read from the files (a planted entry may redirect git itself)."""
    loose = repo / ".git" / MAIN
    if loose.exists():
        return loose.read_text().strip()
    for line in (repo / ".git" / "packed-refs").read_text().splitlines():
        if line.endswith(f" {MAIN}"):
            return line.split(" ")[0]
    raise AssertionError("no main")


def _crash_on(command: str, count: int) -> Callable[[int, Path, tuple[str, ...]], bool]:
    """`CrashingGit`'s `when` for the `count`th call of `command`."""
    return lambda n, repo, args: args[0] == command and n == count


def _after_moves() -> Callable[[int, Path, tuple[str, ...]], bool]:
    """`CrashingGit`'s `when` for the first git call after a run of `update-ref --stdin` calls,
    which is the first after a batch's last ref move (step 5): it picks that one call, once."""
    moved = fired = False

    def when(count: int, repo: Path, args: tuple[str, ...]) -> bool:
        nonlocal moved, fired
        if fired:
            return False
        if args[:2] == ("update-ref", "--stdin"):
            moved = True
            return False
        fired = moved
        return fired

    return when


def _inflated(path: Path) -> bytes:
    """What inflates at every offset of a file's bytes: a pack's objects, read without its
    `.idx`. Only an offset that starts a valid RFC 1950 header is tried (CM 8, CINFO at most
    7, the check bits), since `decompressobj()` refuses any other before it inflates a byte,
    and no offset's tail is copied: what it returns is what trying every offset returns
    (pinned by `test_inflated_is_what_every_offset_inflates`), without the quadratic cost."""
    data = path.read_bytes()
    view = memoryview(data)
    found: list[bytes] = []
    for i in range(len(data) - 1):
        cmf, flg = data[i], data[i + 1]
        if cmf & 0x0F != 8 or cmf >> 4 > 7 or ((cmf << 8) | flg) % 31:
            continue
        try:
            found.append(zlib.decompressobj().decompress(view[i:]))
        except zlib.error:
            continue
    return b"".join(found)


def _corrupt_page(path: Path) -> None:
    """Overwrite, in place, the root page of a vector index's `vectors` table with 0xff, and
    raise the header's change counter, so every connection, an open one too, reads the page
    again and finds it corrupt."""
    reader = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        query = "SELECT rootpage FROM sqlite_master WHERE name = 'vectors'"
        root = reader.execute(query).fetchone()[0]
        size = reader.execute("PRAGMA page_size").fetchone()[0]
    finally:
        reader.close()
    with path.open("r+b") as handle:
        handle.seek(24)
        counter = int.from_bytes(handle.read(4), "big") + 1
        for offset in (24, 92):  # the change counter, and the version-valid-for number
            handle.seek(offset)
            handle.write(counter.to_bytes(4, "big"))
        handle.seek((root - 1) * size)
        handle.write(b"\xff" * size)


class _Blocked(BaseException):
    """A block that ran past its time: not an `Exception`, so no handler of the store takes it."""


@contextmanager
def _within(seconds: float) -> Iterator[None]:
    """Fail, rather than hang, a block still running after `seconds` (the timer guard: a
    `signal.setitimer` on the main thread, whose handler raises `_Blocked` there)."""

    def expired(signum: int, frame: FrameType | None) -> None:
        raise _Blocked

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class _Crash(BaseException):
    """A process killed mid-call: not an `Exception`, so no handler of the store takes it."""


class CrashingGit(Git):
    """A `Git` whose `run` raises `error` at the calls `when(count, repo, args)` picks, where
    `count` is the 1-based number of calls so far of that subcommand (`args[0]`). The error is
    raised before the real call, or after it with `after=True`. With `stdin`, the picked call
    runs with that input instead of its own (and `error` may be None)."""

    def __init__(
        self,
        home: Path,
        error: BaseException | None,
        when: Callable[[int, Path, tuple[str, ...]], bool],
        *,
        after: bool = False,
        stdin: bytes | None = None,
    ) -> None:
        super().__init__(home)
        self.error = error
        self.when = when
        self.after = after
        self.replacement = stdin
        self.counts: dict[str, int] = {}

    def run(
        self,
        repo: Path,
        *args: str,
        stdin: bytes | None = None,
        ok: Collection[int] = (0,),
        at: datetime | None = None,
        bare: bool = False,
        options: Sequence[str] = (),
    ) -> Done:
        self.counts[args[0]] = self.counts.get(args[0], 0) + 1
        picked = self.when(self.counts[args[0]], repo, args)
        if picked and self.replacement is not None:
            stdin = self.replacement
        if picked and self.error is not None and not self.after:
            raise self.error
        done = super().run(repo, *args, stdin=stdin, ok=ok, at=at, bare=bare, options=options)
        if picked and self.error is not None:
            raise self.error
        return done


def _objects(git: Git, repo: Path) -> bytes:
    """Every object of the repository, loose or packed, reachable or not."""
    return git.run(repo, "cat-file", "--batch-all-objects", "--batch").stdout


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _holding(relative: str) -> Plant:
    def plant(git: Git, repo: Path, old: str) -> Path:
        return _write(repo / ".git" / relative, f"{old}\n".encode())

    return plant


def _commondir(git: Git, repo: Path, old: str) -> Path:
    return _write(repo / ".git" / "commondir", b"../..\n")


def _marker_hook(path: Path, marker: Path) -> Path:
    """An executable hook at `path` that touches `marker` when it runs."""
    _write(path, f"#!/bin/sh\n: > '{marker}'\n".encode())
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _hook(git: Git, repo: Path, old: str) -> Path:
    """A hook in a local repository's `.git/hooks`; a bare repository's is `_bare_hook`."""
    return _marker_hook(
        repo / ".git" / "hooks" / "reference-transaction", git.home.parent / "hook-ran"
    )


def _info_exclude(git: Git, repo: Path, old: str) -> Path:
    return _write(repo / ".git" / "info" / "exclude", b"*.tmp\n")


def _description(git: Git, repo: Path, old: str) -> Path:
    return _write(repo / ".git" / "description", b"Unnamed repository\n")


def _index(git: Git, repo: Path, old: str) -> Path:
    git.run(repo, "read-tree", old)
    return repo / ".git" / "index"


def _reflog(git: Git, repo: Path, old: str) -> Path:
    line = f"{'0' * 40} {old} Hivewise <store@hivewise.invalid> 0 +0000\tbatch\n"
    return _write(repo / ".git" / "logs" / "refs" / "heads" / "main", line.encode())


def _remote_head(git: Git, repo: Path, old: str) -> Path:
    git.run(repo, "symbolic-ref", "refs/remotes/origin/HEAD", MAIN)
    return repo / ".git" / "refs" / "remotes" / "origin" / "HEAD"


def _ref(name: str) -> Plant:
    def plant(git: Git, repo: Path, old: str) -> Path:
        git.run(repo, "update-ref", name, old)
        return repo / ".git" / name

    return plant


def _packed_tag(git: Git, repo: Path, old: str) -> Path:
    git.run(repo, "pack-refs", "--all")
    path = repo / ".git" / "packed-refs"
    with path.open("ab") as handle:
        handle.write(f"{old} refs/tags/p\n".encode())
    return path


def _alternates(git: Git, repo: Path, old: str) -> Path:
    other = git.home.parent / "alternate"
    other.mkdir(exist_ok=True)
    git.run(other, "init", "-q", "--template=", "--initial-branch=main", "--object-format=sha1")
    return _write(
        repo / ".git" / "objects" / "info" / "alternates", f"{other}/.git/objects\n".encode()
    )


def _config_worktree(git: Git, repo: Path, old: str) -> Path:
    return _write(repo / ".git" / "config.worktree", b"[core]\n\tbare = false\n")


def _config_hook(git: Git, repo: Path, old: str) -> Path:
    path = repo / ".git" / "config"
    with path.open("ab") as handle:
        handle.write(f"[gc]\n\trecentObjectsHook = echo {old}\n".encode())
    return path


# (id, plant(git, repo, old) -> the path it planted), `old` being the repository's head: one for
# each entry a hand-run git leaves, each of which the allowlist refuses.
_HAND_LEFT: list[tuple[str, Plant]] = [
    ("commondir", _commondir),
    ("worktree", _holding("worktrees/w1/HEAD")),
    ("rebase-merge", _holding("rebase-merge/orig-head")),
    ("rebase-apply", _holding("rebase-apply/autostash")),
    ("orig-head", _holding("ORIG_HEAD")),
    ("fetch-head", _holding("FETCH_HEAD")),
    ("merge-head", _holding("MERGE_HEAD")),
    ("detached-head", _holding("HEAD")),
    ("hook", _hook),
    ("info-exclude", _info_exclude),
    ("description", _description),
    ("index", _index),
    ("reflog", _reflog),
    ("remote-head", _remote_head),
    ("tag", _ref("refs/tags/t")),
    ("master", _ref("refs/heads/master")),
    ("packed-tag", _packed_tag),
    ("alternates", _alternates),
    ("config-worktree", _config_worktree),
    ("config-hook", _config_hook),
]

# --- a remote's bare repositories ---------------------------------------------------------


def _bare(git: Git, path: Path) -> Path:
    """A bare repository as the adapter makes a remote's: its directory made 0700 (with any
    parent missing), then `init --bare` with no template, the files ref format and `main`."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    git.run(
        path,
        "init",
        "-q",
        "--bare",
        "--template=",
        "--ref-format=files",
        "--initial-branch=main",
        "--object-format=sha1",
        bare=True,
    )
    return path


def _bare_repositories(remote: Path) -> list[Path]:
    """Every directory under `remote` holding a `HEAD` and an `objects/`, found by walking the
    files, no link followed: the bare repositories git itself would see."""
    found: list[Path] = []
    for directory, names, files in os.walk(remote, followlinks=False):
        if "HEAD" in files and "objects" in names:
            found.append(Path(directory))
    return sorted(found)


def _bare_main_of(path: Path) -> str | None:
    """A bare repository's `main`, read from the files, loose or packed; None when neither
    holds it."""
    loose = path / MAIN
    if loose.is_file():
        return loose.read_text().strip()
    packed = path / "packed-refs"
    if packed.is_file():
        for line in packed.read_text().splitlines():
            if line.endswith(f" {MAIN}"):
                return line.split(" ")[0]
    return None


def _bare_hook(git: Git, repo: Path, old: str) -> Path:
    """`<repo>/hooks/reference-transaction` in a bare repository, executable, touching
    `git.home.parent / "hook-ran"`."""
    return _marker_hook(repo / "hooks" / "reference-transaction", git.home.parent / "hook-ran")


def _bare_holding(relative: str) -> Plant:
    def plant(git: Git, repo: Path, old: str) -> Path:
        return _write(repo / relative, f"{old}\n".encode())

    return plant


def _bare_hooks_path(git: Git, repo: Path, old: str) -> Path:
    hooks = git.home.parent / "bare-hooks"
    _marker_hook(hooks / "reference-transaction", git.home.parent / "hook-ran")
    path = repo / "config"
    with path.open("ab") as handle:
        handle.write(f"[core]\n\thooksPath = {hooks}\n".encode())
    return path


def _bare_info_exclude(git: Git, repo: Path, old: str) -> Path:
    return _write(repo / "info" / "exclude", b"*.tmp\n")


def _bare_description(git: Git, repo: Path, old: str) -> Path:
    return _write(repo / "description", b"Unnamed repository\n")


def _bare_ref(name: str) -> Plant:
    def plant(git: Git, repo: Path, old: str) -> Path:
        git.run(repo, "update-ref", name, old, bare=True)
        return repo / name

    return plant


def _bare_packed_tag(git: Git, repo: Path, old: str) -> Path:
    git.run(repo, "pack-refs", "--all", bare=True)
    path = repo / "packed-refs"
    with path.open("ab") as handle:
        handle.write(f"{old} refs/tags/p\n".encode())
    return path


def _bare_alternates(git: Git, repo: Path, old: str) -> Path:
    other = _bare(git, git.home.parent / "bare-alternate")
    return _write(repo / "objects" / "info" / "alternates", f"{other}/objects\n".encode())


def _bare_bitmap(git: Git, repo: Path, old: str) -> Path:
    git.run(repo, "repack", "-a", "-d", "-q", "--write-bitmap-index", bare=True)
    bitmaps = sorted((repo / "objects" / "pack").glob("pack-*.bitmap"))
    if not bitmaps:
        raise AssertionError("no bitmap was written")
    return bitmaps[0]


def _bare_not_bare(git: Git, repo: Path, old: str) -> Path:
    path = repo / "config"
    text = path.read_text()
    if "\tbare = true\n" not in text:
        raise AssertionError("no bare line")
    path.write_text(text.replace("\tbare = true\n", "\tbare = false\n"))
    return path


# (id, plant(git, repo, old) -> the path it planted), `old` being the bare repository's `main`:
# one for each entry a hand-run git leaves in a bare repository, each of which `BARE_RULES`
# refuses. Every hook plant in a bare repository is `_bare_hook`.
_BARE_HAND_LEFT: list[tuple[str, Plant]] = [
    ("hook", _bare_hook),
    ("hooks-path", _bare_hooks_path),
    ("info-exclude", _bare_info_exclude),
    ("description", _bare_description),
    ("fetch-head", _bare_holding("FETCH_HEAD")),
    ("orig-head", _bare_holding("ORIG_HEAD")),
    ("tag", _bare_ref("refs/tags/t")),
    ("master", _bare_ref("refs/heads/master")),
    ("remote-ref", _bare_ref("refs/remotes/origin/main")),
    ("packed-tag", _bare_packed_tag),
    ("alternates", _bare_alternates),
    ("bitmap", _bare_bitmap),
    ("not-bare", _bare_not_bare),
    ("detached-head", _bare_holding("HEAD")),
]

# (path under .git, bytes): what a git killed mid-run leaves, which the store clears.
_FORGOTTEN = b"FORGOTTEN zebrafish claim\n"
_LEFTOVERS: list[tuple[str, bytes]] = [
    ("gc.pid", f"{os.getpid()} {socket.gethostname()}".encode()),
    ("packed-refs.lock", b""),
    ("refs/heads/main.lock", b""),
    (
        "packed-refs.new",
        b"# pack-refs with: peeled fully-peeled sorted \n" + b"1" * 40 + b" refs/tags/x\n",
    ),
    ("hivewise-marks", b""),
    ("fast_import_crash_4242", _FORGOTTEN),
    ("objects/pack/tmp_pack_0000ab", _FORGOTTEN),
]


def _save_pack(git: Git, repo: Path) -> dict[str, bytes]:
    """`gc` the repository, then the bytes of each `pack-<id>.pack` and `.rev` it leaves."""
    git.run(repo, "gc", "--quiet")
    pack = repo / ".git" / "objects" / "pack"
    return {
        path.name: path.read_bytes()
        for path in sorted(pack.iterdir())
        if PACK_FILE.fullmatch(path.name) and path.suffix in (".pack", ".rev")
    }


def _plant_orphan(repo: Path, saved: dict[str, bytes], pack_id: str | None = None) -> Path:
    """Write each saved file back into `objects/pack` with no `.idx`, under its own name or as
    `pack-<pack_id>.pack`/`.rev`; the `.pack`'s path."""
    pack = repo / ".git" / "objects" / "pack"
    planted: Path | None = None
    for name, data in saved.items():
        suffix = name.rsplit(".", 1)[1]
        path = pack / (name if pack_id is None else f"pack-{pack_id}.{suffix}")
        path.write_bytes(data)
        if suffix == "pack":
            planted = path
    if planted is None:
        raise ValueError("no pack was saved")
    return planted


def _idx_less(repo: Path) -> list[str]:
    """Every `pack-<id>.pack` or `.rev` under `objects/pack` with no `pack-<id>.idx` beside it."""
    pack = repo / ".git" / "objects" / "pack"
    names = {path.name for path in pack.iterdir()}
    return sorted(
        name
        for name in names
        if PACK_FILE.fullmatch(name)
        and not name.endswith(".idx")
        and f"{name[:45]}.idx" not in names
    )


def _forms(text: str) -> list[bytes]:
    """`text` as a file of the layout writes it (a JSON string with `ensure_ascii`, without its
    quotes, `<` and `>` as JSON escapes), and as raw UTF-8."""
    dumped = json.dumps(text, ensure_ascii=True)[1:-1]
    escaped = dumped.replace("<", "\\u003c").replace(">", "\\u003e")
    return [escaped.encode("ascii"), text.encode("utf-8")]


def _repositories(root: Path) -> list[Path]:
    """Every directory under the store's `root` (the root included) that holds a `.git`,
    found by walking the files, no link followed: the repositories git itself would see."""
    found: list[Path] = []
    for directory, names, _ in os.walk(root, followlinks=False):
        if ".git" in names:
            found.append(Path(directory))
        names[:] = [name for name in names if name != ".git"]
    return sorted(found)


def _files(top: Path) -> Iterator[Path]:
    """Every regular file under `top`, no link followed."""
    for directory, _, names in os.walk(top, followlinks=False):
        for name in sorted(names):
            path = Path(directory) / name
            if stat.S_ISREG(os.lstat(path).st_mode):
                yield path


def _held(root: Path, git: Git, text: str) -> bool:
    """Whether any of `_forms(text)` is anywhere in the store at `root`: in any object, loose
    or packed, reachable or not, of any of its repositories; in the bytes of any file under
    it (a working tree, a reflog, a ref, a journal, `local/`); or in what inflates from any
    file under a `.git` (a pack without its `.idx` included)."""
    __tracebackhide__ = True
    forms = _forms(text)

    def has(data: bytes) -> bool:
        return any(form in data for form in forms)

    repositories = _repositories(root)
    if any(has(_objects(git, repo)) for repo in repositories):
        return True
    if any(has(path.read_bytes()) for path in _files(root)):
        return True
    return any(has(_inflated(path)) for repo in repositories for path in _files(repo / ".git"))


def _remote_held(remote: Path, git: Git, text: str) -> bool:
    """`_held` over a remote: whether any of `_forms(text)` is in any object, loose or packed,
    reachable or not, of any bare repository under `remote` (`_bare_repositories`); in the
    bytes of any file under it (`push.json`, `check`, `id`, a ref, a temporary); or in what
    inflates from any file of a bare repository (a pack without its `.idx` included)."""
    __tracebackhide__ = True
    forms = _forms(text)

    def has(data: bytes) -> bool:
        return any(form in data for form in forms)

    repositories = _bare_repositories(remote)
    objects = (
        git.run(repo, "cat-file", "--batch-all-objects", "--batch", bare=True).stdout
        for repo in repositories
    )
    if any(has(data) for data in objects):
        return True
    if any(has(path.read_bytes()) for path in _files(remote)):
        return True
    return any(has(_inflated(path)) for repo in repositories for path in _files(repo))
