"""`[store] adapter = "git"` through the kb command line: `kb init --adapter git`, the local
commands on the git store, a kb moved between git and SQLite by `kb export` and `kb import
--restore`, and the fixed lines for a missing git extra, a store path that is a file and a
system without flock."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hivewise_core.config import CONFIG_FILENAME, default_config_toml
from hivewise_git.git import Git
from hivewise_git.testing import _forms, _held, _objects, _repositories
from hivewise_harvester.cli import app

runner = CliRunner()

CLAIM = "Deploys are tagged on Monday."


def run(*args: str) -> tuple[int, str, str]:
    result = runner.invoke(app, list(args))
    return result.exit_code, result.stdout, result.stderr


def _init(directory: Path, adapter: str) -> str:
    code, out, err = run("init", "--adapter", adapter, "--dir", str(directory))
    assert code == 0, out + err
    return str(directory)


def _added(claim: str, d: str) -> str:
    code, out, err = run("add", claim, "--dir", d)
    assert code == 0 and out.startswith("added "), out + err
    return out.split()[1]


def _found(d: str) -> bool:
    code, out, err = run("search", "deploys", "--dir", d)
    assert code == 0, out + err
    return CLAIM in out


def _in_objects(store_root: Path, home: Path, text: str) -> bool:
    """Whether `text`, as a file of the layout writes it or raw, is in any object, loose or
    packed, reachable or not, of any repository under the store's root."""
    git = Git(home)
    forms = _forms(text)
    return any(form in _objects(git, repo) for repo in _repositories(store_root) for form in forms)


def _solo_table(text: str) -> str:
    """kb.toml's `[solo]` table, from its header to the next table's."""
    start = text.index("[solo]\n")
    return text[start : text.index("\n[", start) + 1]


def _copy_solo(source: Path, target: Path) -> None:
    """The target kb.toml's `[solo]` table replaced by the source's, so both name one person."""
    source_text = (source / CONFIG_FILENAME).read_text()
    target_text = (target / CONFIG_FILENAME).read_text()
    replaced = target_text.replace(_solo_table(target_text), _solo_table(source_text))
    (target / CONFIG_FILENAME).write_text(replaced)


def _set_secret(monkeypatch: pytest.MonkeyPatch, secret_file: Path) -> None:
    __tracebackhide__ = True
    monkeypatch.setenv("HIVEWISE_KB_SECRET", secret_file.read_text().strip())


def _leaks(out: str, secret_file: Path) -> bool:
    """Whether `out` holds the secret the file holds; no caller's local holds the secret."""
    __tracebackhide__ = True
    return secret_file.read_text().strip() in out


def test_init_add_search_and_forget_on_the_git_store(tmp_path: Path) -> None:
    d = tmp_path / "d"
    _init(d, "git")
    assert (d / "kb-store" / ".git").is_dir()
    assert not (d / "kb.sqlite").exists()
    item_id = _added(CLAIM, str(d))
    assert _found(str(d))
    code, out, err = run("status", "--dir", str(d))
    assert code == 0, out + err
    assert f"store: {d / 'kb-store'}" in out.splitlines()

    home = tmp_path / "probe-home"
    home.mkdir()
    # The positive control: before the forget, the probe finds the claim in the objects.
    found = _in_objects(d / "kb-store", home, CLAIM)
    assert found
    anywhere = _held(d / "kb-store", Git(home), CLAIM)
    assert anywhere

    code, out, err = run("forget", item_id, "--dir", str(d))
    assert code == 0, out + err
    assert not _found(str(d))
    held = _in_objects(d / "kb-store", home, CLAIM)
    assert not held
    kept = _held(d / "kb-store", Git(home), CLAIM)
    assert not kept

    code, out, err = run("init", "--adapter", "git", "--dir", str(d))
    assert code == 1 and "already exists" in err, out + err


def test_the_git_store_works_from_its_own_directory_with_no_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `--dir .` is the default: the store's path is relative, and git must still be given an
    # absolute one (the store makes its root absolute, never resolved).
    d = tmp_path / "kb"
    d.mkdir()
    monkeypatch.chdir(d)
    code, out, err = run("init", "--adapter", "git")
    assert code == 0, out + err
    code, out, err = run("add", CLAIM)
    assert code == 0 and out.startswith("added "), out + err
    code, out, err = run("search", "deploys")
    assert code == 0 and CLAIM in out, out + err
    assert (d / "kb-store" / ".git").is_dir()
    assert (d / "kb-store" / "kb-store").exists() is False


def test_a_kb_moves_between_git_and_sqlite_by_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = _init(tmp_path / "git-kb", "git")
    _added(CLAIM, g)

    # git to SQLite.
    a1, s1 = tmp_path / "a1", tmp_path / "s1"
    code, out, err = run("export", "--out", str(a1), "--secret-out", str(s1), "--dir", g)
    assert code == 0, out + err
    s = _init(tmp_path / "sqlite-kb", "sqlite")
    _copy_solo(tmp_path / "git-kb", tmp_path / "sqlite-kb")
    _set_secret(monkeypatch, s1)
    code, out, err = run("import", str(a1), "--restore", "--dir", s)
    leaked = _leaks(out + err, s1)
    assert not leaked
    assert code == 0, out + err
    assert (tmp_path / "sqlite-kb" / "kb.sqlite").exists()
    assert _found(s)
    # The positive control: the probe finds the secret where it belongs, in the source's
    # local/secret and in the restored SQLite store's meta.
    source_holds = _leaks((tmp_path / "git-kb" / "kb-store" / "local" / "secret").read_text(), s1)
    assert source_holds
    db = sqlite3.connect(tmp_path / "sqlite-kb" / "kb.sqlite")
    try:
        row = db.execute("SELECT value FROM meta WHERE key = 'secret'").fetchone()
    finally:
        db.close()
    target_holds = row is not None and _leaks(str(row[0]), s1)
    assert target_holds

    # SQLite to git.
    a2, s2 = tmp_path / "a2", tmp_path / "s2"
    code, out, err = run("export", "--out", str(a2), "--secret-out", str(s2), "--dir", s)
    assert code == 0, out + err
    g2 = _init(tmp_path / "git-kb-2", "git")
    _copy_solo(tmp_path / "sqlite-kb", tmp_path / "git-kb-2")
    _set_secret(monkeypatch, s2)
    code, out, err = run("import", str(a2), "--restore", "--dir", g2)
    leaked = _leaks(out + err, s2)
    assert not leaked
    assert code == 0, out + err
    assert (tmp_path / "git-kb-2" / "kb-store" / ".git").is_dir()
    assert _found(g2)
    # The positive control: the restore wrote the secret to the git store's local/secret.
    restored = (tmp_path / "git-kb-2" / "kb-store" / "local" / "secret").read_text()
    target_holds = _leaks(restored, s2)
    assert target_holds


def test_the_git_extra_is_named_when_it_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _init(tmp_path / "d", "git")
    monkeypatch.setitem(sys.modules, "hivewise_git", None)
    assert run("status", "--dir", d) == (
        1,
        "",
        '[store] adapter = "git" needs the git extra: '
        "uv sync --package hivewise-harvester --extra git\n",
    )


def test_a_store_path_that_is_a_file_or_a_system_without_flock_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "d"
    d.mkdir()
    taken = d / "taken"
    taken.write_text("not a store\n")
    toml = default_config_toml("git").replace('path = "kb-store"', 'path = "taken"')
    (d / CONFIG_FILENAME).write_text(toml)
    assert run("status", "--dir", str(d)) == (1, "", f"{taken}: [store] path is not a directory\n")
    assert taken.read_text() == "not a store\n"

    # The seam, never os.name: a patched os.name makes typer build a WindowsPath, which
    # cannot be made here.
    (d / CONFIG_FILENAME).write_text(default_config_toml("git"))
    monkeypatch.setattr("hivewise_git._posix", lambda: False)
    assert run("status", "--dir", str(d)) == (1, "", "the git store needs a POSIX system\n")
    assert not (d / "kb-store").exists()
