"""The scope-leak suite on the git store, and the git-only leak test (ruling M5b-R7-1): a
reader who opens one scope's repository alone finds no other scope's text, source link or
Slack ref in any of its git objects, loose or packed, reachable or not, nor in any of its
working-tree files.

The per-scope repositories are the scope filter's second enforcement: `ScopeLeakContract`
pins the first (the filter inside every query) on git, and the tests below pin the second
on the repositories as they stand on disk. Each probe first finds its text in the
repository that should hold it (ruling PF-7). The homes of the records this module writes,
and of the seed's records it names, are pinned as constants, so a `Homes` that files them
elsewhere fails here even though the probe sets below are derived from `Homes` itself."""

from collections import defaultdict
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

import hivewise_git.repos
from hivewise_core.ingest_context import audit
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable.layout import Homes, scope_dir
from hivewise_core.records import MessageKind, MessageState, Notice, NoticeKind, OutboxMessage
from hivewise_core.schema import new_item_id
from hivewise_core.store import Store, StoreSnapshot
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.portability import seed_everything
from hivewise_core.testing.scope_leaks import ScopeLeakContract
from hivewise_git.git import Git
from hivewise_git.repos import RepoSet
from hivewise_git.store import GitStore
from hivewise_git.testing import _files, _forms, _no_sync, _objects, _repositories

# What the first test adds in team:finance: a notice on C, its SENT message, a Slack answer.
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
# Decision 16's message: it names two unrelated teams, so it goes to its recipient's own.
TWO_TEAMS_REF = "slack:D1:5"
TEAMS = ("team:platform", "team:finance")


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


class TestScopeLeaksGit(ScopeLeakContract):
    @pytest.fixture
    def store(
        self,
        embedder: FakeEmbedder,
        clock: FakeClock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> Iterator[Store]:
        # Ruling PF-3: the contract checks the store's logic; Tasks 4 and 5 pin the syncs.
        monkeypatch.setattr(hivewise_git.repos, "durable", _no_sync)
        store = GitStore(tmp_path / "kb", embedder, clock=clock)
        yield store
        store.close()


def _repo(root: Path, scope: str) -> Path:
    """The repository of `scope`'s directory."""
    return root / "scopes" / scope_dir(scope)


def _held_by_home(snap: StoreSnapshot) -> dict[str, set[str]]:
    """The texts of the records whose home is each scope (each item's claim and source
    links, its merged entries' included; each notice's source link and excerpt; each
    message's transport_ref; each `slack_answer` row's related_id), less every text a record
    of another home also holds."""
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


def _missing_kinds(snap: StoreSnapshot, home: str, held: set[str]) -> list[str]:
    """The kinds of probe `held` (home's probe set) lacks: a claim, and for a team a notice
    link, a transport_ref and a `slack_answer` related_id; so no probe set is empty."""
    homes = Homes(snap)
    kinds: dict[str, set[str | None]] = {
        "claim": {item.core.claim for item in snap.items if str(item.core.scope) == home}
    }
    if home.startswith("team:"):
        kinds["notice link"] = {n.source_link for n in snap.notices if homes.of(n) == home}
        kinds["transport_ref"] = {m.transport_ref for m in snap.messages if homes.of(m) == home}
        kinds["related_id"] = {
            e.related_id for e in snap.audit if e.action == "slack_answer" and homes.of(e) == home
        }
    return [kind for kind, texts in kinds.items() if not held & texts]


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
    which names only the home and the repositories (and which part) it leaked into."""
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


def test_one_scopes_repository_holds_no_other_scopes_text(
    tmp_path: Path, git: Git
) -> None:  # ruling M5b-R7-1
    clock = FakeClock()
    root = tmp_path / "kb"
    store = GitStore(root, FakeEmbedder(16), clock=clock)
    try:
        seed_everything(store, clock)
        snap = store.snapshot()
        a = next(i for i in snap.items if i.core.claim == "Deploys are tagged on Monday.")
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
        store.put_notice(notice, actor="ingest")
        store.put_message(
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
            store,
            action="slack_answer",
            item_id=c.core.id,
            actor="p2",
            now=clock(),
            related_id=FINANCE_ANSWER,
        )

        finance = {FINANCE_LINK, FINANCE_EXCERPT, FINANCE_REF, FINANCE_ANSWER}
        pinned = {
            "team:finance": finance,
            "team:platform": {CONTESTED_LINK, A_ANSWER, THREAD_REF},
            "person:p1": {F_ANSWER},  # F's row, moved out of team:platform by the seed's forget
        }
        _alone(root, git, pinned)
        snap = store.snapshot()
        held = _held_by_home(snap)
        for home in (*TEAMS, "org:acme"):
            missing = _missing_kinds(snap, home, held.get(home, set()))
            assert not missing, home
        _alone(root, git, held)

        store.forget(a.core.id, actor="p1")
        # A's contested notice and its Slack answer now live in p1's own repository alone.
        _alone(root, git, {"team:finance": finance, "person:p1": {CONTESTED_LINK, A_ANSWER}})
        snap = store.snapshot()
        held = _held_by_home(snap)
        for home in ("team:finance", "org:acme"):
            missing = _missing_kinds(snap, home, held.get(home, set()))
            assert not missing, home
        _alone(root, git, held)
    finally:
        store.close()


def test_a_message_of_two_unrelated_teams_is_in_the_recipients_repository(
    tmp_path: Path, git: Git
) -> None:  # decision 16
    clock = FakeClock()
    root = tmp_path / "kb"
    store = GitStore(root, FakeEmbedder(16), clock=clock)
    try:
        seed_everything(store, clock)
        contested = next(n for n in store.snapshot().notices if n.source_link == CONTESTED_LINK)
        clock.tick(minutes=1)
        sent = dict(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["p1"],
            notice_id=contested.id,
            created_at=clock.now,
            not_before=clock.now,
            state=MessageState.SENT,
            sent_at=clock.now,
            transport_ref=TWO_TEAMS_REF,
        )
        # First with its scopes not recorded: it is filed with the notice it names, on A.
        store.put_message(OutboxMessage.build(**sent), actor="notifier")
        _alone(root, git, {"team:platform": {TWO_TEAMS_REF}})
        # Then with the two unrelated teams it concerns recorded: it moves to p1's own, and
        # neither team's repository keeps it in a file or an object.
        named = ["team:finance", "team:platform"]
        store.put_message(OutboxMessage.build(**sent, named_scopes=named), actor="notifier")
    finally:
        store.close()

    repositories = _probed(root, git)
    for required in (root, *(_repo(root, team) for team in TEAMS)):
        assert required in repositories  # so neither team's nor the root's probe is vacuous
    _alone(root, git, {"person:p1": {TWO_TEAMS_REF}})
