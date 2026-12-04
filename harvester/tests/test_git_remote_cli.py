"""A git store with a remote through the kb command line (Task 11): `kb init --remote`, the
clone's secret, `kb status`'s `git remote:` line, `kb store sync` and `kb store reclone`, and a
blocked clone's way out, which writes nothing before its own work (rulings M5b2b-R3-1 and
M5b2b-R8-1). And a clone of a shared store, which creates no person until `kb store join`
(M5c Decision 4)."""

from __future__ import annotations

import json
import os
import shutil
import tomllib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import hivewise_git.repos
from hivewise_core.config import CONFIG_FILENAME, load_config
from hivewise_core.records import Dispute
from hivewise_core.schema import Status, new_item_id
from hivewise_git import open_git_store
from hivewise_git.git import Git
from hivewise_git.index import VectorIndex
from hivewise_git.remote import REMOTE_UNREACHABLE, secret_check
from hivewise_git.repos import RepoSet
from hivewise_git.store import DIVERGED, SECRET_NEEDED, UNPUSHED, GitStore
from hivewise_git.sync import Sync
from hivewise_git.testing import _bare_hook, _bare_main_of, _secret_of
from hivewise_harvester.cli import NO_DEVICE_KEY_YET, NOT_JOINED, app
from hivewise_harvester.cli._common import REMOTE_LEAVES
from hivewise_harvester.cli.export_cmd import BLOCKED_EXPORT
from hivewise_harvester.cli.store_cmd import (
    ALREADY_JOINED,
    DISCARDED,
    JOINED,
    NEEDS_A_REMOTE,
    RECLONED,
)
from hivewise_harvester.keys import DEVICE_KEY_FILENAME
from hivewise_harvester.solo import open_solo
from hivewise_harvester.team import NOT_A_STORE_PERSON

runner = CliRunner()

CLAIM = "Deploys are tagged on Monday."
VARIABLE = "HIVEWISE_KB_SECRET"
SYNCED = "git remote: synced"
SEED_HINT = (
    "git remote: unpushed (unreachable); if [store] remote is a new, empty directory, run "
    "kb store sync --seed"
)
SECRET_LINE = (
    "git remote: secret; the remote's KB secret is not this clone's: if [store] remote names "
    "another store's remote, point it back at this store's; if a restore on another clone "
    "replaced the secret, kb export --out ARCHIVE, clone again into a new directory with the "
    "new secret, then kb import ARCHIVE there"
)


# The test's own directory, where every store it makes keeps its `local/secret`.
_TOP: list[Path] = []


def _leaked(text: str) -> bool:
    """Whether `text` holds a KB secret the test holds: the variable's value, or the
    `local/secret` of any store under the test's directory."""
    __tracebackhide__ = True
    held = [(os.environ.get(VARIABLE) or "").strip()]
    held += [path.read_text().strip() for top in _TOP for path in top.rglob("local/secret")]
    return any(secret and secret in text for secret in held)


def run(*args: str) -> tuple[int, str, str]:
    """The command's exit code, stdout and stderr. The output is checked for every KB secret
    the test holds before anything else sees it, so no later assertion can show one."""
    __tracebackhide__ = True
    result = runner.invoke(app, list(args))
    leaked = _leaked(result.stdout + result.stderr)
    assert not leaked
    return result.exit_code, result.stdout, result.stderr


@pytest.fixture(autouse=True)
def _no_secret(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """No test starts with the variable set; a test that clones sets it itself. Every run's
    output is checked against the secrets under `tmp_path` (`_leaked`)."""
    monkeypatch.delenv(VARIABLE, raising=False)
    _TOP[:] = [tmp_path]
    yield
    _TOP.clear()


def _directory(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True)
    path.chmod(0o700)
    return path


def _init(d: Path, remote: Path | str | None = None) -> str:
    args = ["init", "--adapter", "git", "--dir", str(d)]
    if remote is not None:
        args += ["--remote", str(remote)]
    code, out, err = run(*args)
    assert code == 0
    return str(d)


def _added(claim: str, d: Path | str) -> str:
    code, out, err = run("add", claim, "--dir", str(d))
    assert code == 0 and out.startswith("added ")
    return out.split()[1]


def _found(word: str, claim: str, d: Path | str) -> bool:
    code, out, err = run("search", word, "--dir", str(d))
    assert code == 0
    return claim in out


def _lines(*args: str) -> tuple[int, list[str], str]:
    code, out, err = run(*args)
    return code, out.splitlines(), err


def _cloned_with(monkeypatch: pytest.MonkeyPatch, store: Path, suffix: str = "") -> None:
    """The variable set to the secret of the store at `store`, with `suffix` after it."""
    __tracebackhide__ = True
    monkeypatch.setenv(VARIABLE, _secret_of(store) + suffix)


def _store(d: Path) -> GitStore:
    """The git store of the kb in `d`, opened as the CLI opens it."""
    return open_git_store(load_config(d), d)


def _claims(d: Path) -> dict[str, list[Any]]:
    """Each claim of the kb in `d`'s store, with the items holding it."""
    store = _store(d)
    try:
        found: dict[str, list[Any]] = {}
        for item in store.snapshot().items:
            found.setdefault(item.core.claim, []).append(item)
        return found
    finally:
        store.close()


def _files(d: Path) -> dict[str, str]:
    return RepoSet(d / "kb-store", Git(d.parent / "files-home")).read()


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every write a command makes, in order: each `RepoSet.commit` that lands, each write of
    `local/sync.json`, each standing a synchronise takes and each index rebuild; and a marker
    where `GitStore.reclone` and `GitStore.sync` begin, so what came before is visible."""
    seen: list[str] = []

    def recorded(name: str, real: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            seen.append(name)
            return real(*args, **kwargs)

        return call

    commit = RepoSet.commit

    def landed(self: RepoSet, *args: Any, **kwargs: Any) -> bool:
        stood = commit(self, *args, **kwargs)
        if stood:  # a commit with nothing to commit writes nothing
            seen.append("commit")
        return stood

    monkeypatch.setattr(RepoSet, "commit", landed)
    monkeypatch.setattr(
        hivewise_git.repos,
        "write_sync_record",
        recorded("sync.json", hivewise_git.repos.write_sync_record),
    )
    monkeypatch.setattr(Sync, "standing", recorded("standing", Sync.standing))
    monkeypatch.setattr(VectorIndex, "rebuild", recorded("rebuild", VectorIndex.rebuild))
    monkeypatch.setattr(GitStore, "reclone", recorded("reclone", GitStore.reclone))
    monkeypatch.setattr(GitStore, "sync", recorded("sync", GitStore.sync))
    yield seen


def _pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """one, seeding `tmp_path / "remote"`, then two, cloning it through the link
    `tmp_path / "remote-two"` (so two goes offline when the link is removed), the variable
    set to one's secret. The remote, one and two."""
    remote = _directory(tmp_path / "remote")
    one, two = tmp_path / "one", tmp_path / "two"
    _init(one, remote)
    _added(CLAIM, one)
    os.symlink(remote, tmp_path / "remote-two")
    _cloned_with(monkeypatch, one / "kb-store")
    _init(two, tmp_path / "remote-two")
    return remote, one, two


def _conflicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, offline_claim: str | None = None
) -> tuple[Path, Path, Path]:
    """Two blocked as Task 10's conflict case, through the CLI's own stores: one record's
    trust set on two while it is offline (and `offline_claim` added there by kb add), and to
    another value on one, pushed; then `kb store sync` in two refuses the rebase."""
    remote, one, two = _pair(tmp_path, monkeypatch)
    (held,) = _claims(one)[CLAIM]
    os.unlink(tmp_path / "remote-two")
    store = _store(two)
    try:
        store.update_state(held.core.id, trust=0.2, actor="solo")
    finally:
        store.close()
    if offline_claim is not None:
        _added(offline_claim, two)
    os.symlink(remote, tmp_path / "remote-two")
    store = _store(one)
    try:
        store.update_state(held.core.id, trust=0.9, actor="solo")
    finally:
        store.close()
    code, lines, err = _lines("store", "sync", "--dir", str(two))
    assert code == 1
    assert "git remote: diverged (conflict); run kb store reclone" in lines
    return remote, one, two


# --- kb init --remote ------------------------------------------------------------------------


def test_init_seeds_a_remote_and_a_second_init_clones_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _directory(tmp_path / "remote")
    one, two = tmp_path / "one", tmp_path / "two"
    _init(one, remote)
    assert (remote / "root").is_dir()
    _added(CLAIM, one)
    _cloned_with(monkeypatch, one / "kb-store")
    _init(two, remote)
    assert _found("deploys", CLAIM, two)
    other = "Releases are cut on Thursday."
    _added(other, two)
    assert _found("releases", other, one)

    # A relative --remote is the shell's: written absolute, against the current directory.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(VARIABLE)
    _directory(tmp_path / "remote3")
    _init(tmp_path / "three", "remote3")
    written = tomllib.loads((tmp_path / "three" / CONFIG_FILENAME).read_text())
    assert written["store"]["remote"] == str(tmp_path / "remote3")
    assert (tmp_path / "remote3" / "root").is_dir()


def _remote_keys(remote: Path) -> list[str]:
    """The key records the remote's root holds at its `main`: each `keys/` path of its tree."""
    git = Git(remote.parent / "keys-home")
    listed = git.run(remote / "root", "ls-tree", "-r", "--name-only", "main", bare=True)
    return [path for path in listed.stdout.decode().splitlines() if "/keys/" in f"/{path}"]


def test_init_with_a_remote_enrols_no_device_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # final review I-3: no key for the placeholder person `solo` reaches the remote
    remote = _directory(tmp_path / "remote")
    one, two = tmp_path / "one", tmp_path / "two"
    for d in (one, two):
        if d == two:
            _cloned_with(monkeypatch, one / "kb-store")
        code, out, err = run("init", "--adapter", "git", "--remote", str(remote), "--dir", str(d))
        assert code == 0
        assert NO_DEVICE_KEY_YET in out.splitlines()
        assert not (d / DEVICE_KEY_FILENAME).exists()
        store = _store(d)
        try:
            assert store.snapshot().keys == []
        finally:
            store.close()
        assert _remote_keys(remote) == []
    monkeypatch.delenv(VARIABLE)
    # The control: the first signing command enrols one, and the same check finds it.
    _added(CLAIM, one)
    assert (one / DEVICE_KEY_FILENAME).exists()
    assert len(_remote_keys(remote)) == 1
    # Without a remote, kb init enrols one as before.
    _init(tmp_path / "plain")
    assert (tmp_path / "plain" / DEVICE_KEY_FILENAME).exists()


def test_a_clone_without_the_secret_names_the_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _directory(tmp_path / "remote")
    one, two = tmp_path / "one", tmp_path / "two"
    _init(one, remote)
    _added(CLAIM, one)
    code, out, err = run("init", "--adapter", "git", "--remote", str(remote), "--dir", str(two))
    assert code == 1
    assert SECRET_NEEDED in err and VARIABLE in err
    assert "run kb status in this directory" in err
    assert not (two / "kb-store" / ".git").exists()
    # As the line says: the variable set, then kb status in that directory.
    _cloned_with(monkeypatch, one / "kb-store")
    code, out, err = run("status", "--dir", str(two))
    assert code == 0
    assert _found("deploys", CLAIM, two)

    # The variable set, facing a new, empty directory: never seeded.
    empty, third = _directory(tmp_path / "empty"), tmp_path / "third"
    code, out, err = run("init", "--adapter", "git", "--remote", str(empty), "--dir", str(third))
    assert code == 1
    assert REMOTE_UNREACHABLE in err and f"unset {VARIABLE}" in err
    assert "run kb status in this directory" in err
    assert not (empty / "root").exists()
    monkeypatch.delenv(VARIABLE)  # as the line says
    code, out, err = run("status", "--dir", str(third))
    assert code == 0
    assert (empty / "root").is_dir()

    # An empty value is not set: the new directory is seeded.
    monkeypatch.setenv(VARIABLE, "")
    another = _directory(tmp_path / "another")
    _init(tmp_path / "fourth", another)
    assert (another / "root").is_dir()

    # A trailing newline is dropped.
    _cloned_with(monkeypatch, one / "kb-store", "\n")
    code, out, err = run(
        "init", "--adapter", "git", "--remote", str(remote), "--dir", str(tmp_path / "fifth")
    )
    assert code == 0
    assert _found("deploys", CLAIM, tmp_path / "fifth")
    # `run` refused every output above that held a secret. The controls: the check it makes
    # finds the variable's value, and the secret the fifth clone now holds.
    held = _leaked(os.environ[VARIABLE])
    assert held
    held = _leaked((tmp_path / "fifth" / "kb-store" / "local" / "secret").read_text())
    assert held


def test_init_refuses_a_remote_without_the_git_adapter_or_as_a_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "d"
    code, out, err = run("init", "--remote", "/x", "--dir", str(d))
    assert code == 1
    assert "--remote needs --adapter git" in err
    assert not (d / CONFIG_FILENAME).exists()

    monkeypatch.chdir(tmp_path)
    for value in ("https://example.invalid/kb.git", "git@example.invalid:kb.git"):
        # A directory at the value made absolute, so the missing-directory check cannot answer.
        os.makedirs(os.path.abspath(value))
        assert os.path.isdir(os.path.abspath(value))  # the control
        code, out, err = run("init", "--adapter", "git", "--remote", value, "--dir", str(d))
        assert code == 1
        assert "[store] remote is a directory, never a URL" in err, value
        assert "--remote must be an existing directory" not in err
        named = "example.invalid" in err
        assert not named
        assert not (d / CONFIG_FILENAME).exists()
        assert not (d / "kb-store").exists()

    missing = tmp_path / "missing-remote"
    code, out, err = run("init", "--adapter", "git", "--remote", str(missing), "--dir", str(d))
    assert code == 1
    assert "--remote must be an existing directory; make it first" in err
    named = str(missing) in err
    assert not named
    assert not (d / CONFIG_FILENAME).exists()


def test_a_restore_moves_into_a_git_kb_with_an_empty_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # ruling PF-2
    source = tmp_path / "source"
    _init(source)
    _added(CLAIM, source)
    archive, secret_file = tmp_path / "A", tmp_path / "S"
    code, out, err = run(
        "export", "--out", str(archive), "--secret-out", str(secret_file), "--dir", str(source)
    )
    assert code == 0
    _cloned_with(monkeypatch, source / "kb-store")

    # The variable already set for the restore: kb init cannot seed, the restore does.
    empty, target = _directory(tmp_path / "empty"), tmp_path / "target"
    code, out, err = run("init", "--adapter", "git", "--remote", str(empty), "--dir", str(target))
    assert code == 1
    assert not (empty / "root").exists()
    code, out, err = run("import", str(archive), "--restore", "--dir", str(target))
    assert code == 0
    assert (empty / "root").is_dir()
    assert _found("deploys", CLAIM, target)
    clone = tmp_path / "clone"
    _init(clone, empty)  # the variable holds the restored secret
    assert _found("deploys", CLAIM, clone)

    # kb init seeding first, the variable unset, then the restore with it set.
    monkeypatch.delenv(VARIABLE)
    second, later = _directory(tmp_path / "second"), tmp_path / "later"
    _init(later, second)
    _cloned_with(monkeypatch, source / "kb-store")
    code, out, err = run("import", str(archive), "--restore", "--dir", str(later))
    assert code == 0
    assert _found("deploys", CLAIM, later)
    code, lines, err = _lines("status", "--dir", str(later))
    assert code == 0 and SYNCED in lines


# --- kb status ---------------------------------------------------------------------------------


def test_status_names_the_remote_and_its_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _directory(tmp_path / "remote")
    one = tmp_path / "one"
    _init(one, remote)
    _added(CLAIM, one)
    code, out, err = run("status", "--dir", str(one))
    assert code == 0
    (leaves,) = [line for line in out.splitlines() if line.startswith("text leaves this machine: ")]
    assert REMOTE_LEAVES in leaves
    assert SYNCED in out.splitlines()
    shown = str(remote) in out
    assert not shown
    assert str(remote) in (one / CONFIG_FILENAME).read_text()  # the control
    code, out, err = run("status", "--json", "--dir", str(one))
    assert code == 0
    data = json.loads(out)
    assert REMOTE_LEAVES in data["text_leaves_machine"]
    assert data["git_remote"] == {
        "unpushed": False,
        "blocked": None,
        "last": "ok",
        "seed_hint": False,
    }

    # The share unmounted, one write: unpushed, and no seed hint, since the store has a base.
    away = tmp_path / "away"
    os.rename(remote, away)
    _added("Written while the share was away.", one)
    code, lines, err = _lines("status", "--dir", str(one))
    assert code == 0
    assert "git remote: unpushed (unreachable)" in lines
    assert "kb store sync --seed" not in "\n".join(lines)

    # A store with commits that never had a remote, given one naming an empty directory.
    plain = tmp_path / "plain"
    _init(plain)
    _added(CLAIM, plain)
    empty = _directory(tmp_path / "empty")
    text = (plain / CONFIG_FILENAME).read_text()
    (plain / CONFIG_FILENAME).write_text(
        text.replace("[store]\n", f"[store]\nremote = {json.dumps(str(empty))}\n", 1)
    )
    code, lines, err = _lines("status", "--dir", str(plain))
    assert code == 0
    assert SEED_HINT in lines
    code, out, err = run("status", "--json", "--dir", str(plain))
    assert code == 0
    assert json.loads(out)["git_remote"]["seed_hint"] is True
    code, out, err = run("store", "sync", "--seed", "--dir", str(plain))
    assert code == 0
    code, lines, err = _lines("status", "--dir", str(plain))
    assert code == 0 and SYNCED in lines

    # Back and synced, then a hook planted in the remote's root repository: damaged.
    os.rename(away, remote)
    code, lines, err = _lines("store", "sync", "--dir", str(one))
    assert code == 0 and SYNCED in lines
    git = Git(tmp_path / "home")
    main = _bare_main_of(remote / "root")
    assert main is not None
    _bare_hook(git, remote / "root", main)
    code, lines, err = _lines("store", "sync", "--dir", str(one))
    assert code == 1
    assert "git remote: damaged" in lines
    code, lines, err = _lines("status", "--dir", str(one))
    assert code == 0
    assert "git remote: damaged" in lines
    assert SYNCED not in lines
    shutil.rmtree(remote / "root" / "hooks")  # an empty hooks/ still fails BARE_RULES
    code, lines, err = _lines("status", "--dir", str(one))
    assert code == 0 and SYNCED in lines  # the control

    # The remote's check replaced, as a restore elsewhere leaves it.
    os.unlink(remote / "check")
    (remote / "check").write_text(secret_check("1" * 64) + "\n")
    code, lines, err = _lines("status", "--dir", str(one))
    assert code == 0
    assert SECRET_LINE in lines

    # No remote: no line, no key, and the remote is not where text leaves.
    bare = tmp_path / "bare"
    _init(bare)
    code, out, err = run("status", "--dir", str(bare))
    assert code == 0
    assert "git remote" not in out
    assert REMOTE_LEAVES not in out
    code, out, err = run("status", "--json", "--dir", str(bare))
    assert code == 0
    assert "git_remote" not in json.loads(out)


# --- kb store sync and kb store reclone -------------------------------------------------------


def test_store_sync_and_reclone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, two = _conflicted(tmp_path, monkeypatch)
    code, lines, err = _lines("store", "sync", "--dir", str(two))
    assert code == 1
    assert "git remote: diverged (conflict); run kb store reclone" in lines
    code, out, err = run("store", "reclone", "--dir", str(two))
    assert code == 1
    assert UNPUSHED in err
    code, lines, err = _lines("store", "reclone", "--discard-unpushed", "--dir", str(two))
    assert code == 0
    assert lines == [RECLONED, DISCARDED]
    code, lines, err = _lines("store", "sync", "--dir", str(two))
    assert code == 0
    assert SYNCED in lines


def test_the_way_out_of_a_blocked_clone_keeps_its_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: list[str]
) -> None:  # ruling M5b2b-R3-1
    offline = "Kept through the reclone by the archive."
    _, one, two = _conflicted(tmp_path, monkeypatch, offline_claim=offline)
    assert offline in _claims(two)  # the control: Y is held, unpushed
    archive, secret_file = tmp_path / "A", tmp_path / "S"
    before = _files(two)
    writes.clear()
    code, out, err = run(
        "export", "--out", str(archive), "--secret-out", str(secret_file), "--dir", str(two)
    )
    assert code == 0
    assert archive.exists() and secret_file.exists()
    kept = secret_file.read_text() == _secret_of(two / "kb-store") + "\n"
    assert kept
    assert writes == ["commit"]  # the export's own audit row, and nothing else
    after = _files(two)
    (added,) = set(after) - set(before)
    assert {path: text for path, text in after.items() if path != added} == before
    (row,) = after[added].splitlines()
    assert json.loads(row)["event"]["action"] == "export"

    writes.clear()
    code, out, err = run("status", "--dir", str(two))
    assert code == 0
    assert "git remote: diverged (conflict); run kb store reclone" in out.splitlines()
    assert writes == []
    assert _files(two) == after

    code, out, err = run("store", "reclone", "--discard-unpushed", "--dir", str(two))
    assert code == 0
    assert writes[0] == "reclone"
    assert offline not in _claims(two)

    code, out, err = run("import", str(archive), "--dir", str(two))
    assert code == 0
    # `run` refused every output above that held a secret; the control: its check finds the
    # secret the secret file holds.
    held = _leaked(secret_file.read_text())
    assert held
    (queued,) = _claims(two)[offline]
    assert queued.status == Status.CANDIDATE and queued.core.approval is None
    assert queued.core.author.person_id == "solo"
    code, out, err = run("store", "sync", "--dir", str(one))
    assert code == 0
    (pulled,) = _claims(one)[offline]
    assert pulled.core.id == queued.core.id
    assert archive.exists() and secret_file.exists()


def test_a_blocked_clone_whose_solo_person_was_erased_has_its_way_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: list[str]
) -> None:  # ruling M5b2b-R8-1
    remote, one, two = _pair(tmp_path, monkeypatch)
    os.unlink(tmp_path / "remote-two")  # two offline
    code, out, err = run("forget", "--person", "solo", "--yes", "--dir", str(two))
    assert code == 0
    later = "Queued by one after two erased its person."
    _added(later, one)  # pushed; its author is solo
    os.symlink(remote, tmp_path / "remote-two")

    writes.clear()
    code, lines, err = _lines("status", "--dir", str(two))
    assert code == 0
    assert "git remote: diverged (rules); run kb store reclone" in lines
    assert DIVERGED not in err
    # The open's own synchronise blocked the store; nothing was written after it.
    assert writes[-1] != "commit" and "commit" not in writes
    solo = open_solo(two)
    try:
        assert solo.store.is_erased("solo")  # the control: nothing re-created the person
    finally:
        solo.store.close()

    archive, secret_file = tmp_path / "A", tmp_path / "S"
    writes.clear()
    code, out, err = run(
        "export", "--out", str(archive), "--secret-out", str(secret_file), "--dir", str(two)
    )
    assert code == 1
    assert BLOCKED_EXPORT in err and DIVERGED not in err
    assert not archive.exists() and not secret_file.exists()
    assert writes == []

    writes.clear()
    code, lines, err = _lines("store", "sync", "--dir", str(two))
    assert code == 1
    assert "git remote: diverged (rules); run kb store reclone" in lines
    assert DIVERGED not in err
    assert writes == ["sync"]

    writes.clear()
    code, out, err = run("store", "reclone", "--dir", str(two))
    assert code == 1
    assert UNPUSHED in err and DIVERGED not in err
    assert writes == ["reclone"]

    writes.clear()
    code, lines, err = _lines("store", "reclone", "--discard-unpushed", "--dir", str(two))
    assert code == 0
    assert lines == [RECLONED, DISCARDED]
    assert writes[0] == "reclone"
    code, lines, err = _lines("status", "--dir", str(two))
    assert code == 0 and SYNCED in lines
    assert _found("queued", later, two)


def test_store_commands_need_a_git_store_with_a_remote(tmp_path: Path) -> None:
    sqlite = tmp_path / "sqlite"
    code, out, err = run("init", "--dir", str(sqlite))
    assert code == 0
    plain = tmp_path / "plain"
    _init(plain)
    for d in (sqlite, plain):
        for args in (
            ("store", "sync"),
            ("store", "sync", "--seed"),
            ("store", "reclone"),
            ("store", "reclone", "--discard-unpushed"),
        ):
            code, out, err = run(*args, "--dir", str(d))
            assert code == 1, (d, args)
            assert NEEDS_A_REMOTE in err, (d, args)


# --- a clone of a shared store, and kb store join (Decision 4) -------------------------------


def _solo_named(d: Path, person_id: str) -> None:
    """kb.toml's `[solo]` naming `person_id`, its person scope with it: `[solo]` as it is when
    copied from another machine. rewrite_solo_identity takes only the ids sign-in mints."""
    path = d / CONFIG_FILENAME
    text = path.read_text()
    assert 'person_id = "solo"' in text and 'scope = "person:solo"' in text  # the default
    text = text.replace('person_id = "solo"', f'person_id = "{person_id}"', 1)
    path.write_text(text.replace('scope = "person:solo"', f'scope = "person:{person_id}"', 1))


def _persons(d: Path) -> list[str]:
    store = _store(d)
    try:
        return [person.person_id for person in store.list_persons()]
    finally:
        store.close()


def _tips(remote: Path) -> dict[str, str]:
    """Every bare repository under `remote`, by its path there, with its `refs/heads/main`,
    read as `_remote_keys` reads the remote."""
    git = Git(remote.parent / "tips-home")
    tips: dict[str, str] = {}
    for head in sorted(remote.rglob("HEAD")):
        repo = head.parent
        if not (repo / "objects").is_dir():
            continue
        done = git.run(repo, "rev-parse", "--verify", "refs/heads/main", bare=True, ok=(0, 128))
        tips[str(repo.relative_to(remote))] = done.stdout.decode().strip()
    assert tips  # the control: the remote's repositories were found
    return tips


def _audited(d: Path) -> int:
    store = _store(d)
    try:
        return len(store.query_audit())
    finally:
        store.close()


def _seeded(tmp_path: Path) -> tuple[Path, Path]:
    """one, seeding `tmp_path / "remote"` with `[solo]` person "alice", then one kb add, so the
    store holds alice; then an open dispute whose stored owner, "ghost", is no one, which a
    reroute gives an owner, and kb store sync. The remote and one."""
    remote = _directory(tmp_path / "remote")
    one = tmp_path / "one"
    _init(one, remote)
    _solo_named(one, "alice")
    item_id = _added(CLAIM, one)
    store = _store(one)
    try:
        (item,) = [item for item in store.snapshot().items if item.core.id == item_id]
        dispute = Dispute(
            id=new_item_id(),
            scope=str(item.core.scope),
            item_ids=[item_id],
            owner="ghost",
            opened_at=datetime.now(UTC),
        )
        store.open_dispute(dispute, actor="alice")
    finally:
        store.close()
    code, out, err = run("store", "sync", "--dir", str(one))
    assert code == 0
    return remote, one


def _machines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """`_seeded`'s remote and one, then two, cloning the remote with the variable set, its
    `[solo]` left at the default "solo": a clone of a shared store, not joined. The remote,
    one and two."""
    remote, one = _seeded(tmp_path)
    _cloned_with(monkeypatch, one / "kb-store")
    two = tmp_path / "two"
    _init(two, remote)
    return remote, one, two


def _placed(command: tuple[str, ...], tmp_path: Path) -> tuple[str, ...]:
    return tuple(str(tmp_path / "out") if word == "OUT" else word for word in command)


@pytest.mark.parametrize(
    "command",
    [
        ("add", CLAIM),
        ("review", "list"),
        ("key", "list"),
        ("harvest",),
        ("questions", "list"),
        ("export", "--out", "OUT"),
        ("ask", "Who tags the deploys?"),
        ("disputes",),
    ],
    ids=lambda c: c[0],
)
def test_an_unjoined_clone_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]
) -> None:
    remote, one, two = _machines(tmp_path, monkeypatch)
    persons, tips, audited = _persons(two), _tips(remote), _audited(two)
    code, out, err = run(*_placed(command, tmp_path), "--dir", str(two))
    leaked = _leaked(out + err)
    assert not leaked
    assert code == 1
    assert err.splitlines() == [NOT_A_STORE_PERSON]
    assert _persons(two) == persons == ["alice"]
    assert _tips(remote) == tips
    assert _audited(two) == audited  # no refused_export row, nor any other
    assert not (two / DEVICE_KEY_FILENAME).exists()
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "command",
    [("status",), ("store", "sync"), ("export", "--plain", "--out", "OUT")],
    ids=lambda c: " ".join(c[:2]),
)
def test_the_commands_an_unjoined_clone_may_run_write_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]
) -> None:
    remote, one, two = _machines(tmp_path, monkeypatch)
    tips, audited = _tips(remote), _audited(two)
    code, out, err = run(*_placed(command, tmp_path), "--dir", str(two))
    assert code == 0
    assert _persons(two) == ["alice"]
    assert _tips(remote) == tips
    # status reroutes no dispute here; the plain export audits nothing
    assert _audited(two) == audited
    if command == ("status",):
        assert NOT_JOINED in out.splitlines()
    if command[0] == "export":
        assert (tmp_path / "out").is_dir()  # the control: the export ran


def test_init_clones_a_shared_store_and_writes_no_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, one = _seeded(tmp_path)
    tips = _tips(remote)
    _cloned_with(monkeypatch, one / "kb-store")
    three = tmp_path / "three"
    code, out, err = run("init", "--adapter", "git", "--remote", str(remote), "--dir", str(three))
    assert code == 0
    assert _persons(three) == ["alice"]
    assert _tips(remote) == tips
    assert not (three / DEVICE_KEY_FILENAME).exists()
    # The control: init let the clone through, and the rule still holds for a write.
    code, out, err = run("add", CLAIM + " again", "--dir", str(three))
    assert code == 1
    assert err.splitlines() == [NOT_A_STORE_PERSON]


def test_store_join_adds_the_person_and_every_clone_sees_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, one, two = _machines(tmp_path, monkeypatch)
    code, out, err = run("store", "join", "--dir", str(two))
    assert code == 0 and out.splitlines()[-1] == JOINED.format(person_id="solo")
    assert _persons(two) == ["alice", "solo"]
    assert run("store", "sync", "--dir", str(one))[0] == 0
    assert _persons(one) == ["alice", "solo"]
    assert run("store", "join", "--dir", str(two))[1].splitlines()[-1] == ALREADY_JOINED
    assert run("add", CLAIM + " again", "--dir", str(two))[0] == 0  # the control: joined, it writes


def test_store_join_needs_a_remote_and_an_unblocked_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: list[str]
) -> None:  # ruling M5b2b-R8-1: a blocked store is never joined, and nothing is written
    plain = tmp_path / "plain"
    _init(plain)
    code, out, err = run("store", "join", "--dir", str(plain))
    assert code == 1
    assert err.splitlines() == [NEEDS_A_REMOTE]

    _, _, two = _conflicted(tmp_path, monkeypatch)
    writes.clear()
    code, out, err = run("store", "join", "--dir", str(two))
    assert code == 1
    assert err.splitlines() == ["git remote: diverged (conflict); run kb store reclone"]
    assert writes == []


def test_a_copied_solo_table_needs_no_join(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    remote, one, two = _machines(tmp_path, monkeypatch)
    _solo_named(two, "alice")
    assert run("add", CLAIM + " too", "--dir", str(two))[0] == 0
    assert _persons(two) == ["alice"]


def test_the_seeding_machine_and_a_store_with_no_remote_create_their_person(
    tmp_path: Path,
) -> None:
    remote = _directory(tmp_path / "remote")
    seeding = tmp_path / "seeding"
    _init(seeding, remote)
    _added(CLAIM, seeding)
    assert _persons(seeding) == ["solo"]

    plain = tmp_path / "plain"
    _init(plain)
    _added(CLAIM, plain)
    assert _persons(plain) == ["solo"]
