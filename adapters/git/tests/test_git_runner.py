import fcntl
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hivewise_core.errors import ConfigError
from hivewise_core.testing.factories import T0
from hivewise_git.git import Git, GitError, git_date, git_environment

BATCH_MESSAGE = "batch 000000000001-0000abcd"
IDENTITY = "Hivewise <store@hivewise.invalid>"


@pytest.fixture
def git(tmp_path: Path) -> Git:
    return Git(tmp_path / "home")


@pytest.fixture
def repo(tmp_path: Path, git: Git) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git.run(path, "init", "-q", "--initial-branch=main", "--object-format=sha1")
    return path


def _empty_commit(git: Git, repo: Path, at: datetime) -> str:
    tree = git.run(repo, "mktree", stdin=b"").stdout.decode().strip()
    commit = git.run(repo, "commit-tree", tree, "-m", BATCH_MESSAGE, at=at).stdout.decode().strip()
    git.run(repo, "update-ref", "refs/heads/main", commit, "")
    return commit


def _executable(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


def _marker_hook(hooks: Path, marker: Path) -> None:
    hooks.mkdir(parents=True, exist_ok=True)
    _executable(hooks / "reference-transaction", f"#!/bin/sh\ncat >/dev/null\n: > '{marker}'\n")


def _hostile_process(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The process environment of a user whose own git set-up would name, sign and hook a
    commit, and send git to another directory."""
    hostile = tmp_path / "hostile"
    hooks = hostile / "hooks"
    _marker_hook(hooks, tmp_path / "ran")
    config = hostile / ".gitconfig"
    config.write_text(
        "[user]\n\tname = Leaky\n\temail = leaky@example.test\n"
        "[commit]\n\tgpgsign = true\n"
        f"[core]\n\thooksPath = {hooks}\n"
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("HOME", str(hostile))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_DIR", str(elsewhere))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Leaky")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Leaky")


def test_the_environment_is_built_from_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hostile_process(monkeypatch, tmp_path)
    planted = any("Leaky" in value for value in os.environ.values())
    assert planted
    home = tmp_path / "home"
    env = git_environment(home)
    leaked = any("Leaky" in value for value in env.values())
    assert not leaked
    assert set(env) == {
        "PATH",
        "HOME",
        "XDG_CONFIG_HOME",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_TERMINAL_PROMPT",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "LC_ALL",
        "TZ",
    }
    assert env["HOME"] == str(home)
    assert env["XDG_CONFIG_HOME"] == str(home / "xdg")
    assert env["GIT_CONFIG_GLOBAL"] == env["GIT_CONFIG_SYSTEM"] == os.devnull
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["LC_ALL"] == "C"
    assert env["TZ"] == "UTC"
    assert env["PATH"] == os.environ["PATH"]
    for role in ("AUTHOR", "COMMITTER"):
        assert f"{env[f'GIT_{role}_NAME']} <{env[f'GIT_{role}_EMAIL']}>" == IDENTITY
    assert git_date(T0) == f"@{int(T0.timestamp())} +0000"
    assert git_date(datetime(1960, 1, 1, tzinfo=UTC)) == "@0 +0000"


def test_a_commit_ignores_the_users_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: Git, repo: Path
) -> None:
    _hostile_process(monkeypatch, tmp_path)
    _marker_hook(repo / ".git" / "hooks", tmp_path / "ran-local")
    _empty_commit(git, repo, T0)
    log = git.run(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>|%at|%s", "refs/heads/main")
    assert log.stdout.decode().strip() == (
        f"{IDENTITY}|{IDENTITY}|{int(T0.timestamp())}|{BATCH_MESSAGE}"
    )
    assert not (tmp_path / "ran").exists()
    assert not (tmp_path / "ran-local").exists()
    lines = git.run(repo, "config", "--list", "--show-origin").stdout.decode().splitlines()
    stray = [
        line
        for line in lines
        if not (line.startswith(f"file:{repo}/.git/config") or line.startswith("command line:"))
    ]
    assert stray == []
    for option in (
        "core.fsync=all",
        "core.fsyncmethod=fsync",
        "maintenance.auto=false",
        "repack.updateserverinfo=false",
        "gc.writecommitgraph=false",
        "gc.cruftpacks=false",
        "fastimport.unpacklimit=0",
    ):
        assert f"command line:\t{option}" in lines, option


def test_git_never_looks_past_the_repository_it_is_given(tmp_path: Path, git: Git) -> None:
    outer = tmp_path / "outer"
    outer.mkdir()
    git.run(outer, "init", "-q", "--initial-branch=main", "--object-format=sha1")
    head = _empty_commit(git, outer, T0)
    scope = outer / "kb" / "scopes" / "team" / "x"
    scope.mkdir(parents=True)
    before = git.run(outer, "for-each-ref").stdout
    with pytest.raises(GitError) as found:
        git.run(scope, "rev-parse", "-q", "--verify", "refs/heads/main", ok=(0, 1))
    assert found.value.returncode == 128
    with pytest.raises(GitError):
        git.run(scope, "update-ref", "refs/heads/planted", head)
    assert git.run(outer, "for-each-ref").stdout == before
    with pytest.raises(ValueError):
        git.run(Path("kb"), "rev-parse", "--git-dir")


def test_every_git_inherits_the_held_descriptor(tmp_path: Path) -> None:
    fd = os.open(tmp_path / "held", os.O_RDWR | os.O_CREAT, 0o600)
    held = fcntl.fcntl(fd, fcntl.F_DUPFD, 100)
    seen = tmp_path / "seen"
    # A Python script, not a shell one: dash and macOS sh keep their own script open on a
    # descriptor from 10 up, which could be the one probed.
    fake = _executable(
        tmp_path / "fake",
        f"#!{sys.executable} -I\n"
        "import os\n"
        "try:\n"
        f"    os.fstat({held})\n"
        "except OSError:\n"
        "    answer = 'no\\n'\n"
        "else:\n"
        "    answer = 'yes\\n'\n"
        f"with open({str(seen)!r}, 'w') as out:\n"
        "    out.write(answer)\n",
    )
    home = tmp_path / "home"
    try:
        Git(home, executable=str(fake), hold=held).run(tmp_path, "status")
        assert seen.read_text() == "yes\n"
        Git(home, executable=str(fake)).run(tmp_path, "status")
        assert seen.read_text() == "no\n"
    finally:
        os.close(held)
        os.close(fd)


def test_an_error_quotes_nothing(git: Git, repo: Path, capfd: pytest.CaptureFixture[str]) -> None:
    _empty_commit(git, repo, T0)
    command = ("show", "refs/heads/main:zebrafish-path.md")
    control = subprocess.run(
        ["git", f"--git-dir={repo}/.git", *command],
        cwd=repo,
        env=git_environment(git.home),
        capture_output=True,
        check=False,
    )
    said = b"zebrafish" in control.stderr
    assert said
    with pytest.raises(GitError) as found:
        git.run(repo, *command)
    e = found.value
    quoted = "zebrafish" in str(e) or "zebrafish" in repr(e)
    assert not quoted
    assert str(e) == "git show failed (128)"
    assert (e.command, e.returncode) == ("show", 128)
    assert e.__cause__ is None
    assert e.__context__ is None
    assert capfd.readouterr().err == ""
    done = git.run(repo, "rev-parse", "-q", "--verify", "refs/heads/nope", ok=(0, 1))
    assert done.returncode == 1


def test_a_git_that_cannot_start_quotes_no_path(tmp_path: Path, git: Git) -> None:
    gone = tmp_path / "scopes" / "person" / "zebrafish"
    planted = "zebrafish" in str(gone)
    assert planted
    with pytest.raises(GitError) as found:
        git.run(gone, "rev-parse", "--git-dir")
    e = found.value
    quoted = "zebrafish" in str(e) or "zebrafish" in repr(e)
    assert not quoted
    assert str(e) == "git rev-parse failed (-1)"
    assert (e.command, e.returncode) == ("rev-parse", -1)
    assert e.__cause__ is None
    assert e.__context__ is None


def _fake(tmp_path: Path, line: str) -> Path:
    """An executable that prints `line` and nothing else."""
    index = sum(1 for _ in tmp_path.glob("fake-*"))
    return _executable(
        tmp_path / f"fake-{index}",
        f"#!{sys.executable} -I\nimport sys\nsys.stdout.write({line + chr(10)!r})\n",
    )


def test_an_old_missing_or_odd_git_is_refused(tmp_path: Path, git: Git) -> None:
    home = tmp_path / "home"
    old = Git(home, executable=str(_fake(tmp_path, "git version 2.39.5 (Apple Git-154)")))
    assert old.version() == (2, 39)
    with pytest.raises(ConfigError) as found:
        old.check_version()
    assert str(found.value) == "the git store needs git 2.54 or newer"
    for line in ("git version 2.54.0 (Apple Git-157)", "git version 3.0.0"):
        Git(home, executable=str(_fake(tmp_path, line))).check_version()
    odd = _fake(tmp_path, "nonsense zebrafish")
    said = b"zebrafish" in subprocess.run([str(odd)], capture_output=True, check=True).stdout
    assert said
    with pytest.raises(ConfigError) as found:
        Git(home, executable=str(odd)).check_version()
    quoted = "zebrafish" in str(found.value) or "zebrafish" in repr(found.value)
    assert not quoted
    assert str(found.value) == "the git executable did not report a version"
    with pytest.raises(ConfigError) as found:
        Git(home, executable=str(tmp_path / "absent")).check_version()
    assert str(found.value) == "the git store needs the git executable"
    assert found.value.__cause__ is None
    assert found.value.__context__ is None
    git.check_version()


def test_a_hung_git_is_a_git_error(tmp_path: Path) -> None:
    orphan = tmp_path / "orphan"
    started = tmp_path / "started"
    fake = _executable(
        tmp_path / "fake",
        "#!/bin/sh\n"
        'case "$1" in warm) exit 0 ;; esac\n'
        f"(sleep 1; touch '{orphan}') &\n"
        f": > '{started}'\n"
        "sleep 5\n",
    )
    # macOS checks a new executable at its first start, which can take longer than the
    # timeout; a first run that returns at once keeps that out of the timed one.
    subprocess.run([str(fake), "warm"], check=True)
    hung = Git(tmp_path / "home", executable=str(fake), timeout=0.2)
    began = time.monotonic()
    with pytest.raises(GitError) as found:
        hung.run(tmp_path, "gc")
    elapsed = time.monotonic() - began
    assert elapsed < 2
    assert str(found.value) == "git gc failed (timeout)"
    assert found.value.returncode is None
    assert found.value.__cause__ is None
    assert found.value.__context__ is None
    assert started.exists()  # the background child was running when git was stopped
    time.sleep(2)
    orphaned = orphan.exists()
    assert not orphaned
