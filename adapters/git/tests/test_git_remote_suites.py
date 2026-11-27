"""The store, scope-leak and erasure contracts on a git store with a remote (M5b's first exit
item): the three suites run over `testing._contract_store(remote=True)`, a store at `tmp_path /
"kb"` whose remote is the bare repositories under `tmp_path / "remote"`, with the syncs
stubbed (decision 30).

Each case ends, before its store closes, with `_pushed`: the store records nothing unpushed,
no block and `last` "ok", and every local repository's `main` is its bare repository's at the
remote, one bare repository for each local one. So every write a case makes has reached the
remote, and a contract case that passes only without a remote fails here."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from hivewise_core.models import FakeEmbedder
from hivewise_core.store import Store
from hivewise_core.testing.contract import StoreContract
from hivewise_core.testing.erasure import ErasureContract
from hivewise_core.testing.factories import FakeClock, make_item
from hivewise_core.testing.scope_leaks import ScopeLeakContract
from hivewise_git.remote import ROOT
from hivewise_git.store import GitStore, SyncState
from hivewise_git.testing import (
    _bare_main_of,
    _bare_repositories,
    _contract_store,
    _main_of,
    _repositories,
)


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder(16)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def _pushed(store: GitStore, tmp_path: Path) -> None:
    """The store at `tmp_path / "kb"` has pushed everything it holds: its sync state is
    nothing unpushed, no block, `last` "ok"; and each bare repository under `tmp_path /
    "remote"` (`<remote>/root` for the root, `<remote>/<path>` for the scope at `<path>`) has
    the `main` of its local repository, with one bare repository for each local one."""
    assert store.sync_state() == SyncState(False, None, "ok")
    root, remote = tmp_path / "kb", tmp_path / "remote"
    local = {
        (ROOT if repo == root else repo.relative_to(root).as_posix()): _main_of(repo)
        for repo in _repositories(root)
    }
    at_remote = {
        bare.relative_to(remote).as_posix(): _bare_main_of(bare)
        for bare in _bare_repositories(remote)
    }
    assert at_remote == local


@pytest.fixture
def remote_store(
    embedder: FakeEmbedder, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[GitStore]:
    with _contract_store(tmp_path, embedder, clock, monkeypatch, remote=True) as store:
        yield store
        _pushed(store, tmp_path)


class TestGitStoreRemote(StoreContract):
    @pytest.fixture
    def store(self, remote_store: GitStore) -> Store:
        return remote_store


class TestScopeLeaksGitRemote(ScopeLeakContract):
    @pytest.fixture
    def store(self, remote_store: GitStore) -> Store:
        return remote_store


class TestErasureGitRemote(ErasureContract):
    @pytest.fixture
    def store(self, remote_store: GitStore) -> Store:
        return remote_store


def test_the_fixture_fails_a_store_that_does_not_push(
    tmp_path: Path, embedder: FakeEmbedder, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _contract_store(tmp_path, embedder, clock, monkeypatch, remote=True) as store:
        store.insert([make_item(claim="Pushed before the remote went away.")], actor="ingest")
        _pushed(store, tmp_path)  # the positive control: a store that pushes passes
        remote, away = tmp_path / "remote", tmp_path / "away"
        remote.rename(away)
        store.insert([make_item(claim="Written while the remote is away.")], actor="ingest")
        away.rename(remote)
        with pytest.raises(AssertionError):
            _pushed(store, tmp_path)
