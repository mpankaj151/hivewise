"""Scope leaks at the remote (Task 13): the per-scope repositories are the scope filter's second
enforcement, and they stay so at the remote. A reader who copies one scope's bare repository
alone, or the root's, finds no other scope's text, source link or Slack ref in any of its
objects, loose or packed, reachable or not, nor in any byte under it; no file at the top of the
remote (`lock`, `push.json`, `check`, `id`) holds one either; and a second clone keeps each
scope in its own repository.

Each probe first finds its text where it should be (the positive control), and every probe is a
boolean computed before the one assertion of its home, which names the home and the repositories
it leaked into, never the text. The homes of the records this module writes, and of the seed's
records it names, are pinned as constants (copied from `test_git_scope_leaks.py`), so a `Homes`
that files them elsewhere fails here even though the derived probe sets come from `Homes`
itself."""

import os
import shutil
from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from pathlib import Path

import pytest

from hivewise_core.ingest_context import audit
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable.layout import Homes, record_json, scope_dir
from hivewise_core.records import MessageKind, MessageState, Notice, NoticeKind, OutboxMessage
from hivewise_core.schema import new_item_id
from hivewise_core.store import StoreSnapshot
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.portability import seed_everything
from hivewise_git.git import Git
from hivewise_git.remote import RemoteSet
from hivewise_git.repos import RepoSet
from hivewise_git.store import GitStore, SyncState
from hivewise_git.testing import (
    _bare_repositories,
    _clones,
    _files,
    _forms,
    _inflated,
    _objects,
    _remote_held,
    _repositories,
    _secret_of,
)

# What the seeded clone adds in team:finance: a notice on C, its SENT message, a Slack answer.
FINANCE_LINK = "notice://finance-1"
FINANCE_EXCERPT = "The finance ledger notice excerpt."
FINANCE_REF = "slack:F7:9"
FINANCE_ANSWER = "F7:1"
# The seed's contested notice (on A, to p1), its Slack answer citing A, and its SENT dispute
# thread over A and B.
CONTESTED_LINK = "notice://n1"
A_ANSWER = "C9:1"
THREAD_REF = "slack:C9:3"
# The Slack answer citing F, which the seed forgets (ruling M5b-R7-2: its row moves to p1's).
F_ANSWER = "C9:2"
PINNED: dict[str, set[str]] = {
    "team:finance": {FINANCE_LINK, FINANCE_EXCERPT, FINANCE_REF, FINANCE_ANSWER},
    "team:platform": {CONTESTED_LINK, A_ANSWER, THREAD_REF},
    "person:p1": {F_ANSWER},
}
ROOT = "records"  # the root repository's own home: the records no scope holds
PARTIAL = ("root", "scopes/team/platform")  # what the copied remote of the second test holds


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder(16)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def closing() -> Iterator[ExitStack]:
    """Closes every store a test hands it, however the test ends."""
    with ExitStack() as stack:
        yield stack


def _seeded(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> tuple[GitStore, GitStore]:
    """Two clones of one remote; on the first, `seed_everything` and the finance records of
    `PINNED`, each pushed."""
    a, b = _clones(tmp_path, embedder, clock)
    closing.callback(a.close)
    closing.callback(b.close)
    seed_everything(a, clock)
    snap = a.snapshot()
    c = next(i for i in snap.items if i.core.claim == "Finance closes the books on the fifth.")
    clock.tick(minutes=1)
    notice = Notice.build(
        id=new_item_id(),
        recipient="p2",
        kind=NoticeKind.CONTESTED,
        item_id=c.core.id,
        source_link=FINANCE_LINK,
        excerpt=FINANCE_EXCERPT,
        captured_at=clock.now,
        created_at=clock.now,
    )
    a.put_notice(notice, actor="ingest")
    a.put_message(
        OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["p2"],
            notice_id=notice.id,
            item_id=c.core.id,
            created_at=clock.now,
            not_before=clock.now,
            state=MessageState.SENT,
            sent_at=clock.now,
            transport_ref=FINANCE_REF,
            named_scopes=["team:finance"],
        ),
        actor="notifier",
    )
    audit(
        a,
        action="slack_answer",
        item_id=c.core.id,
        actor="p2",
        now=clock(),
        related_id=FINANCE_ANSWER,
    )
    assert a.sync_state() == SyncState(False, None, "ok")  # every write was pushed
    return a, b


def _held_by_home(snap: StoreSnapshot) -> dict[str, set[str]]:
    """The texts of the records whose home is each scope (each item's claim and source
    links, its merged entries' included; each notice's source link and excerpt; each
    message's transport_ref; each `slack_answer` row's related_id), less every text a record
    of another home also holds (`test_git_scope_leaks.py`'s, copied)."""
    homes = Homes(snap)
    texts: dict[str, set[str]] = defaultdict(set)
    for item in snap.items:
        home = str(item.core.scope)
        texts[home].add(item.core.claim)
        texts[home].update(source.link for source in item.core.sources)
        texts[home].update(merged.source.link for merged in item.merged_sources)
    for notice in snap.notices:
        texts[homes.of(notice)].update(
            text for text in (notice.source_link, notice.excerpt) if text is not None
        )
    for message in snap.messages:
        if message.transport_ref is not None:
            texts[homes.of(message)].add(message.transport_ref)
    for event in snap.audit:
        if event.action == "slack_answer" and event.related_id is not None:
            filed = homes.of(event)
            assert filed is not None  # a slack_answer row names an item: never `records/`
            texts[filed].add(event.related_id)
    homes_of: dict[str, int] = defaultdict(int)
    for held in texts.values():
        for text in held:
            homes_of[text] += 1
    return {home: {t for t in held if homes_of[t] == 1} for home, held in texts.items()}


def _homes(snap: StoreSnapshot) -> dict[str, set[str]]:
    """Every home's probe set: the pinned texts, those `_held_by_home` derives, and for the
    root's own home (`ROOT`) each person's record, which only `records/` holds."""
    held = _held_by_home(snap)
    for home, texts in PINNED.items():
        held.setdefault(home, set()).update(texts)
    held[ROOT] = {record_json(person) for person in snap.persons}
    for home in (ROOT, *PINNED, "org:acme"):
        assert held.get(home), home  # no probe set the tests lean on is empty
    return held


def _bare_dir(remote: Path, home: str) -> Path:
    """The bare repository at the remote that holds `home`'s records."""
    return remote / "root" if home == ROOT else remote / "scopes" / scope_dir(home)


def _bare_objects(git: Git, path: Path) -> bytes:
    """Every object of the bare repository at `path`, loose or packed, reachable or not."""
    return git.run(path, "cat-file", "--batch-all-objects", "--batch", bare=True).stdout


def _bytes_under(path: Path) -> bytes:
    """Every byte of every file under `path`, and what inflates from each; a NUL between
    files, so no text is found across two of them."""
    files = list(_files(path))
    return b"\0".join([*(f.read_bytes() for f in files), *(_inflated(f) for f in files)])


def _probed_remote(remote: Path, git: Git) -> list[Path]:
    """The remote's bare repositories, found by walking the files, and checked against the
    set `RemoteSet` names."""
    repositories = _bare_repositories(remote)
    found = RemoteSet(remote, git)
    assert set(repositories) == {found.directory(repo) for repo in found.repositories()}
    assert remote / "root" in repositories
    return repositories


def _top_bytes(remote: Path) -> bytes:
    """The files at the top of the remote, beside its repositories: `lock`, `check`, `id`,
    and `push.json` when one stands."""
    files = sorted(path for path in remote.iterdir() if path.is_file())
    assert {path.name for path in files} >= {"lock", "check", "id"}  # the probe's control
    return b"\0".join(path.read_bytes() for path in files)


def test_one_scopes_remote_holds_no_other_scopes_text(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:  # ruling M5b-R7-1, at the remote
    remote = tmp_path / "remote"
    a, _ = _seeded(tmp_path, embedder, clock, closing)
    held = _homes(a.snapshot())
    repositories = _probed_remote(remote, git)
    for home in held:
        assert _bare_dir(remote, home) in repositories, home
    objects = {repo: _bare_objects(git, repo) for repo in repositories}
    raw = {repo: _bytes_under(repo) for repo in repositories}
    top = _top_bytes(remote)
    for home, texts in sorted(held.items()):
        own = _bare_dir(remote, home)
        forms = [_forms(text) for text in sorted(texts)]
        inside = [any(form in objects[own] for form in each) for each in forms]
        leaks = [
            str(repo.relative_to(remote))
            for repo in repositories
            if repo != own
            and any(form in objects[repo] or form in raw[repo] for each in forms for form in each)
        ]
        at_top = any(form in top for each in forms for form in each)
        assert (all(inside), leaks, at_top) == (True, [], False), home


def test_a_clone_of_two_repositories_holds_no_third_scopes_text(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    remote, partial = tmp_path / "remote", tmp_path / "partial"
    a, _ = _seeded(tmp_path, embedder, clock, closing)
    held = _homes(a.snapshot())
    for name in PARTIAL:
        shutil.copytree(remote / name, partial / name, symlinks=True)
    assert _bare_repositories(partial) == sorted(partial / name for name in PARTIAL)
    others = sorted(
        text
        for home, texts in held.items()
        if home == "team:finance" or home.startswith("person:")
        for text in texts
    )
    kept = sorted(held["team:platform"])
    in_full = [_remote_held(remote, git, text) for text in others]
    in_copy = [_remote_held(partial, git, text) for text in kept]
    # The controls: the full remote holds every other scope's text, and the copy its own.
    assert (all(in_full), all(in_copy)) == (True, True)
    leaked = [_remote_held(partial, git, text) for text in others]
    assert not any(leaked)


def _repo(root: Path, scope: str) -> Path:
    """The repository of `scope`'s directory."""
    return root / "scopes" / scope_dir(scope)


def _probed(root: Path, git: Git) -> list[Path]:
    """The store's repositories, found by walking the files (not by the code under test),
    and checked against the set the store itself names."""
    repositories = _repositories(root)
    assert repositories == RepoSet(root, git).repositories()
    assert root in repositories
    return repositories


def _tree_bytes(root: Path, repo: Path) -> bytes:
    """The working-tree files of one repository: `records/**` for the root (never the nested
    scope repositories), every regular file under a scope's directory less its `.git`."""
    if repo == root:
        top = root / "records"
        return b"\0".join(path.read_bytes() for path in _files(top)) if top.is_dir() else b""
    return b"\0".join(  # a NUL between files, so no text is found across two of them
        path.read_bytes() for path in _files(repo) if ".git" not in path.relative_to(repo).parts
    )


def _alone(root: Path, git: Git, held: Mapping[str, set[str]]) -> None:
    """Each text of held[h] is in both the objects and the working-tree files of h's
    repository (the control), and in neither the objects nor the files of any other
    repository, the root's included: the booleans are computed before the one assertion,
    which names only the home and the repositories (and which part) it leaked into
    (`test_git_scope_leaks.py`'s, copied)."""
    repositories = _probed(root, git)
    objects = {repo: _objects(git, repo) for repo in repositories}
    trees = {repo: _tree_bytes(root, repo) for repo in repositories}
    for home, texts in sorted(held.items()):
        own = _repo(root, home)
        for text in sorted(texts):
            forms = _forms(text)
            in_objects = any(form in objects.get(own, b"") for form in forms)
            in_files = any(form in trees.get(own, b"") for form in forms)
            leaks = [
                f"{repo.relative_to(root)} {part}"
                for repo in repositories
                if repo != own
                for part, data in (("objects", objects[repo]), ("files", trees[repo]))
                if any(form in data for form in forms)
            ]
            assert (in_objects, in_files, leaks) == (True, True, []), home


def test_a_second_clone_keeps_each_scope_in_its_own_repository(
    tmp_path: Path, git: Git, embedder: FakeEmbedder, clock: FakeClock, closing: ExitStack
) -> None:
    a, b = _seeded(tmp_path, embedder, clock, closing)
    assert b.sync() == SyncState(False, None, "ok")  # b pulls the seeded remote
    held = _held_by_home(a.snapshot())
    for home, texts in PINNED.items():
        held.setdefault(home, set()).update(texts)
    assert b.snapshot() == a.snapshot()
    _alone(tmp_path / "kb-1", git, held)
    # And a first clone of the seeded remote, which fetches each repository whole.
    os.symlink("remote", tmp_path / "remote-2")
    c = GitStore(
        tmp_path / "kb-2",
        embedder,
        clock=clock,
        remote=tmp_path / "remote-2",
        clone_secret=_secret_of(tmp_path / "kb-0"),
    )
    closing.callback(c.close)
    assert c.snapshot() == a.snapshot()
    _alone(tmp_path / "kb-2", git, held)
