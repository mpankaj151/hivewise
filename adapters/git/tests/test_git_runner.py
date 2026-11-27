import fcntl
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hivewise_core.errors import ConfigError
from hivewise_core.testing.factories import T0
from hivewise_git.git import (
    FETCH_FLAGS,
    FETCH_OPTIONS,
    GIT_OPTIONS,
    LOCAL_STAGED,
    REMOTE_STAGED,
    ZERO,
    Git,
    GitError,
    git_date,
    git_environment,
)
from hivewise_git.repos import CONFIG_LINE, PACK_FILE, RepoSet
from hivewise_git.testing import _within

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


# --- remotes: a bare repository, and fetches -----------------------------------------------

_HOOKS = ("reference-transaction", "pre-receive", "update", "post-receive", "post-update")
_LOOSE_OBJECT = re.compile(r"objects/[0-9a-f]{2}/.*")


def _bare(git: Git, path: Path) -> Path:
    """A bare repository made as the adapter makes a remote's: no template, `main`."""
    path.mkdir()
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


def _other(git: Git, path: Path) -> Path:
    """A local repository made as `RepoSet._init` makes one (no hooks/, info/ or description,
    which the allowlist refuses)."""
    path.mkdir()
    git.run(
        path,
        "init",
        "-q",
        "--template=",
        "--ref-format=files",
        "--initial-branch=main",
        "--object-format=sha1",
    )
    return path


def _tip(git: Git, repo: Path, *, bare: bool = False) -> str | None:
    done = git.run(repo, "rev-parse", "-q", "--verify", "refs/heads/main", ok=(0, 1), bare=bare)
    return done.stdout.decode().strip() or None


def _commit(git: Git, repo: Path, text: bytes) -> str:
    """A commit holding one file of `text`, on top of `main` when it is born; `main` moves to
    it."""
    blob = git.run(repo, "hash-object", "-w", "--stdin", stdin=text).stdout.decode().strip()
    entry = f"100644 blob {blob}\tnote.md\n".encode()
    tree = git.run(repo, "mktree", stdin=entry).stdout.decode().strip()
    parent = _tip(git, repo)
    parents = () if parent is None else ("-p", parent)
    commit = git.run(repo, "commit-tree", tree, *parents, "-m", BATCH_MESSAGE, at=T0)
    tip = commit.stdout.decode().strip()
    git.run(repo, "update-ref", "refs/heads/main", tip)
    return tip


def _land(git: Git, bare: Path, new: str, old: str | None) -> None:
    """Move the bare repository's `main` to a fetched commit and drop its staging ref."""
    script = (
        "start\n"
        f"update refs/heads/main {new} {old or ZERO}\n"
        "option no-deref\n"
        f"delete {REMOTE_STAGED}{new}\n"
        "prepare\n"
        "commit\n"
    )
    git.run(bare, "update-ref", "--stdin", stdin=script.encode(), bare=True)


def _entries(top: Path) -> list[str]:
    """Every file under `top`, and every empty directory with a trailing "/", relative to it."""
    found: list[str] = []
    for directory, names, files in os.walk(top, followlinks=False):
        relative = Path(directory).relative_to(top)
        found.extend((relative / name).as_posix() for name in files)
        if not names and not files and Path(directory) != top:
            found.append(f"{relative.as_posix()}/")
    return sorted(found)


def _refs(git: Git, repo: Path, *, bare: bool = False) -> str:
    return git.run(
        repo, "for-each-ref", "--format=%(objectname) %(refname)", bare=bare
    ).stdout.decode()


def test_a_bare_repository_is_reached_by_its_own_directory(tmp_path: Path, git: Git) -> None:
    bare = _bare(git, tmp_path / "r")
    assert _entries(bare) == [
        "HEAD",
        "config",
        "objects/info/",
        "objects/pack/",
        "refs/heads/",
        "refs/tags/",
    ]
    # Not an exact text: macOS's git adds ignorecase and precomposeunicode lines, Linux's not.
    lines = (bare / "config").read_text().splitlines()
    assert "\tbare = true" in lines
    assert all(CONFIG_LINE.fullmatch(line.replace("bare = true", "bare = false")) for line in lines)
    done = git.run(bare, "rev-parse", "--is-bare-repository", bare=True)
    assert done.stdout == b"true\n"
    explicit = ("-c", "safe.bareRepository=explicit")
    done = git.run(bare, "rev-parse", "--is-bare-repository", bare=True, options=explicit)
    assert done.returncode == 0
    with pytest.raises(ValueError):
        git.run(Path("r"), "rev-parse", "--is-bare-repository", bare=True)


def test_a_fetch_run_in_a_bare_repository_lands_one_pack_and_one_ref(
    tmp_path: Path, git: Git, repo: Path
) -> None:
    tip = _commit(git, repo, b"one\n")
    refspec = f"+refs/heads/main:{REMOTE_STAGED}{tip}"
    bare = _bare(git, tmp_path / "bare")
    git.fetch(bare, repo, refspec, bare=True)
    assert _refs(git, bare, bare=True) == f"{tip} {REMOTE_STAGED}{tip}\n"
    entries = _entries(bare)
    assert "FETCH_HEAD" not in entries
    assert not any(entry.startswith("refs/remotes") for entry in entries)
    assert not any(_LOOSE_OBJECT.fullmatch(entry) for entry in entries)
    packs = sorted(entry.removeprefix("objects/pack/") for entry in entries if "pack-" in entry)
    assert all(PACK_FILE.fullmatch(name) for name in packs)
    assert [name.rsplit(".", 1)[1] for name in packs] == ["idx", "pack", "rev"]
    # Control: without transfer.unpackLimit, so few objects arrive loose.
    control = _bare(git, tmp_path / "control")
    git.run(
        control,
        "fetch",
        *FETCH_FLAGS,
        str(repo),
        refspec,
        bare=True,
        options=("-c", "protocol.file.allow=always"),
    )
    loose = any(_LOOSE_OBJECT.fullmatch(entry) for entry in _entries(control))
    assert loose


def test_a_fetch_lands_one_pack_whatever_the_targets_config_says(
    tmp_path: Path, git: Git, repo: Path
) -> None:
    # Ruling T1b-1: a fetch.unpackLimit in the repository's config outranks transfer.unpackLimit
    # on the command line, so FETCH_OPTIONS names fetch.unpackLimit too.
    tip = _commit(git, repo, b"one\n")
    for name, bare, refspec in (
        ("bare", True, f"+refs/heads/main:{REMOTE_STAGED}{tip}"),
        ("other", False, LOCAL_STAGED),
    ):
        target = _bare(git, tmp_path / name) if bare else _other(git, tmp_path / name)
        git.run(target, "config", "fetch.unpackLimit", "100", bare=bare)
        git.fetch(target, repo, refspec, bare=bare)
        entries = _entries(target if bare else target / ".git")
        assert not any(_LOOSE_OBJECT.fullmatch(entry) for entry in entries), name
        packs = sorted(entry.rsplit(".", 1)[1] for entry in entries if "/pack-" in entry)
        assert packs == ["idx", "pack", "rev"], name
    # Control: with that config and only transfer.unpackLimit=1, the objects arrive loose.
    control = _bare(git, tmp_path / "control")
    git.run(control, "config", "fetch.unpackLimit", "100", bare=True)
    git.run(
        control,
        "fetch",
        *FETCH_FLAGS,
        str(repo),
        f"+refs/heads/main:{REMOTE_STAGED}{tip}",
        bare=True,
        options=("-c", "protocol.file.allow=always", "-c", "transfer.unpackLimit=1"),
    )
    loose = any(_LOOSE_OBJECT.fullmatch(entry) for entry in _entries(control))
    assert loose


def test_a_fetch_into_a_local_repository_lands_in_the_staging_ref(
    tmp_path: Path, git: Git, repo: Path
) -> None:
    tip = _commit(git, repo, b"one\n")
    other = _other(git, tmp_path / "other")
    git.fetch(other, repo, LOCAL_STAGED)
    assert _refs(git, other) == f"{tip} refs/hivewise/staged\n"
    dot = other / ".git"
    for name in ("FETCH_HEAD", "index", "logs", "refs/remotes"):
        assert not (dot / name).exists(), name
    assert RepoSet(other, git)._check_git(other) is None
    # Control: the same fetch without --no-write-fetch-head writes FETCH_HEAD.
    git.run(other, "fetch", "--quiet", "--no-tags", str(repo), LOCAL_STAGED, options=FETCH_OPTIONS)
    assert (dot / "FETCH_HEAD").exists()


def test_no_fetch_may_name_main_or_another_ref(tmp_path: Path, git: Git, repo: Path) -> None:
    tip = _commit(git, repo, b"one\n")
    other = _other(git, tmp_path / "other")
    bare = _bare(git, tmp_path / "bare")
    before = (_entries(other), _entries(bare))
    for refspec in (
        "+refs/heads/main:refs/heads/main",
        "refs/heads/main:refs/hivewise/staged",
        f"refs/heads/main:{REMOTE_STAGED}{tip}",
        "+refs/heads/main:refs/tags/t",
        f"+refs/heads/main:{REMOTE_STAGED}{'A' * 40}",
        f"+refs/heads/main:{REMOTE_STAGED}{'a' * 39}",
        f"+refs/heads/other:{LOCAL_STAGED.split(':')[1]}",
    ):
        for target, bare_target in ((other, False), (bare, True)):
            with pytest.raises(ValueError):
                git.fetch(target, repo, refspec, bare=bare_target)
    # Ruling T1b-2: the refspec's form follows `bare`. A remote's fetch lands in
    # refs/hivewise/staged/<40 hex>, a local one in refs/hivewise/staged exactly.
    with pytest.raises(ValueError):
        git.fetch(bare, repo, LOCAL_STAGED, bare=True)
    with pytest.raises(ValueError):
        git.fetch(other, repo, f"+refs/heads/main:{REMOTE_STAGED}{tip}")
    assert (_entries(other), _entries(bare)) == before
    # Pinned on this git: a fetch into the checked-out branch is refused by git itself too.
    done = git.run(
        other,
        "fetch",
        *FETCH_FLAGS,
        str(repo),
        "+refs/heads/main:refs/heads/main",
        options=FETCH_OPTIONS,
        ok=range(256),
    )
    assert done.returncode == 128


def test_a_fetch_reaches_only_the_file_protocol(
    tmp_path: Path, git: Git, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(git, repo, b"one\n")
    other = _other(git, tmp_path / "other")

    def no_process(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a process started")

    with monkeypatch.context() as patch:
        patch.setattr("hivewise_git.git.subprocess.Popen", no_process)
        with pytest.raises(ValueError):
            git.fetch(other, Path("relative/repo"), LOCAL_STAGED)
    with pytest.raises(GitError) as found:
        git.run(other, "fetch", *FETCH_FLAGS, str(repo), LOCAL_STAGED)
    assert (found.value.command, found.value.returncode) == ("fetch", 128)
    with _within(5), pytest.raises(GitError) as found:
        url = "https://example.invalid/x.git"
        git.run(other, "fetch", *FETCH_FLAGS, url, LOCAL_STAGED, options=FETCH_OPTIONS)
    assert found.value.returncode == 128
    # An ssh transport is refused by policy before ssh starts: a fake ssh that would leave a
    # marker never runs, and runs once the policy allows ssh (the control).
    marker = tmp_path / "ssh-ran"
    fake = _executable(tmp_path / "fake-ssh", f"#!/bin/sh\n: > '{marker}'\nexit 1\n")
    ssh = ("-c", f"core.sshCommand={fake}")
    for url in ("ssh://example.invalid/x", "example.invalid:x"):
        with _within(5), pytest.raises(GitError) as found:
            options = (*FETCH_OPTIONS, *ssh)
            git.run(other, "fetch", *FETCH_FLAGS, url, LOCAL_STAGED, options=options)
        assert found.value.returncode == 128, url
        started = marker.exists()
        assert not started, url
        with _within(5), pytest.raises(GitError):
            options = (*FETCH_OPTIONS, *ssh, "-c", "protocol.ssh.allow=always")
            git.run(other, "fetch", *FETCH_FLAGS, url, LOCAL_STAGED, options=options)
        started = marker.exists()
        assert started, url
        marker.unlink()
    assert _refs(git, other) == ""


def test_a_fetch_reaches_a_path_with_a_space_and_a_quote(tmp_path: Path, git: Git) -> None:
    source = tmp_path / 'a dir\'s "store"'
    source.mkdir()
    git.run(source, "init", "-q", "--initial-branch=main", "--object-format=sha1")
    tip = _commit(git, source, b"one\n")
    bare = _bare(git, tmp_path / "bare")
    git.fetch(bare, source, f"+refs/heads/main:{REMOTE_STAGED}{tip}", bare=True)
    assert _refs(git, bare, bare=True) == f"{tip} {REMOTE_STAGED}{tip}\n"


def test_no_git_outlives_a_fetch(
    tmp_path: Path, git: Git, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tip = _commit(git, repo, b"one\n")
    bare = _bare(git, tmp_path / "bare")
    other = _other(git, tmp_path / "other")
    started: list[tuple[int, list[str]]] = []

    class Recording(subprocess.Popen[bytes]):
        def __init__(self, args: list[str], *rest: Any, **kwargs: Any) -> None:
            super().__init__(args, *rest, **kwargs)
            started.append((self.pid, list(args)))

    monkeypatch.setattr("hivewise_git.git.subprocess.Popen", Recording)
    git.fetch(bare, repo, f"+refs/heads/main:{REMOTE_STAGED}{tip}", bare=True)
    git.fetch(other, repo, LOCAL_STAGED)
    fetches = [argv for _, argv in started if "fetch" in argv]
    assert len(fetches) == 2
    for pid, _ in started:
        # The group is gone, or on macOS holds only zombies (ruling T1-3): nothing is left.
        with pytest.raises((ProcessLookupError, PermissionError)):
            os.killpg(pid, 0)
    # That flag, not the group check, guards against a maintenance child that detaches into a
    # session of its own.
    assert all("--no-auto-maintenance" in argv for argv in fetches)
    assert all(f"--upload-pack={git.upload_pack()}" in argv for argv in fetches)


def test_a_remote_hook_never_runs(tmp_path: Path, git: Git, repo: Path) -> None:
    marker = tmp_path / "hook-ran"
    bare = _bare(git, tmp_path / "bare")
    (bare / "hooks").mkdir()
    for name in _HOOKS:
        _executable(bare / "hooks" / name, f"#!/bin/sh\ncat >/dev/null\n: > '{marker}'\n")
    first = _commit(git, repo, b"one\n")
    git.fetch(bare, repo, f"+refs/heads/main:{REMOTE_STAGED}{first}", bare=True)
    _land(git, bare, first, None)
    second = _commit(git, repo, b"two\n")
    git.fetch(bare, repo, f"+refs/heads/main:{REMOTE_STAGED}{second}", bare=True)
    _land(git, bare, second, first)
    other = _other(git, tmp_path / "other")
    git.fetch(other, bare, LOCAL_STAGED)
    git.run(bare, "gc", "--prune=now", "--quiet", bare=True)
    assert _refs(git, bare, bare=True) == f"{second} refs/heads/main\n"
    assert _refs(git, other) == f"{second} refs/hivewise/staged\n"
    ran = marker.exists()
    assert not ran
    # Control: a push of a commit the bare repository lacks runs receive-pack's hooks there
    # (a push of a ref already up to date sends no command and runs none).
    _commit(git, repo, b"three\n")
    git.run(
        repo,
        "push",
        "-q",
        str(bare),
        "refs/heads/main:refs/heads/main",
        options=("-c", "protocol.file.allow=always"),
    )
    ran = marker.exists()
    assert ran


def test_ancestry_tells_a_rewrite_from_a_fast_forward(git: Git, repo: Path) -> None:
    a = _empty_commit(git, repo, T0)
    b = _commit(git, repo, b"b\n")
    tree = git.run(repo, "rev-parse", f"{b}^{{tree}}").stdout.decode().strip()
    c = git.run(repo, "commit-tree", tree, "-m", BATCH_MESSAGE, at=T0).stdout.decode().strip()
    assert len({a, b, c}) == 3

    def ancestor(x: str, y: str) -> int:
        done = git.run(repo, "merge-base", "--is-ancestor", x, y, ok=range(256))
        return done.returncode

    assert ancestor(a, b) == 0
    assert ancestor(a, a) == 0
    assert ancestor(b, a) == 1
    assert ancestor(a, c) == 1
    assert ancestor(c, a) == 1
    assert ancestor("3" * 40, b) == 128


def test_a_bare_gc_writes_no_bitmap(tmp_path: Path, git: Git, repo: Path) -> None:
    tip = _commit(git, repo, b"one\n")
    bare = _bare(git, tmp_path / "bare")
    git.fetch(bare, repo, f"+refs/heads/main:{REMOTE_STAGED}{tip}", bare=True)
    _land(git, bare, tip, None)
    pack = bare / "objects" / "pack"
    git.run(bare, "gc", "--prune=now", "--quiet", bare=True)
    names = sorted(os.listdir(pack))
    assert names
    assert all(PACK_FILE.fullmatch(name) for name in names), names
    # Control: a bare repository's gc writes a bitmap when the option allows it.
    bitmaps = ("-c", "repack.writeBitmaps=true")
    git.run(bare, "gc", "--prune=now", "--quiet", bare=True, options=bitmaps)
    written = any(name.endswith(".bitmap") for name in os.listdir(pack))
    assert written


def _probe(tmp_path: Path, seen: Path, descriptors: tuple[int, ...]) -> Path:
    """A fake git (a Python script, see below) writing, for each descriptor, whether it is open."""
    return _executable(
        tmp_path / "probe",
        f"#!{sys.executable} -I\n"
        "import os\n"
        "answers = []\n"
        f"for fd in {descriptors!r}:\n"
        "    try:\n"
        "        os.fstat(fd)\n"
        "    except OSError:\n"
        "        answers.append('no')\n"
        "    else:\n"
        "        answers.append('yes')\n"
        f"with open({str(seen)!r}, 'w') as out:\n"
        "    out.write(' '.join(answers) + '\\n')\n",
    )


def test_every_git_inherits_both_held_descriptors(tmp_path: Path) -> None:
    first = os.open(tmp_path / "held", os.O_RDWR | os.O_CREAT, 0o600)
    second = os.open(tmp_path / "also", os.O_RDWR | os.O_CREAT, 0o600)
    # Descriptors from 100 up: dash and macOS sh keep their own script open from 10 up.
    held = fcntl.fcntl(first, fcntl.F_DUPFD, 100)
    also = fcntl.fcntl(second, fcntl.F_DUPFD, 110)
    seen = tmp_path / "seen"
    fake = str(_probe(tmp_path, seen, (held, also)))
    home = tmp_path / "home"
    try:
        Git(home, executable=fake, hold=held, also_hold=also).run(tmp_path, "status")
        assert seen.read_text() == "yes yes\n"
        Git(home, executable=fake, hold=held).run(tmp_path, "status")
        assert seen.read_text() == "yes no\n"
        Git(home, executable=fake, also_hold=also).run(tmp_path, "status")
        assert seen.read_text() == "no yes\n"
    finally:
        for fd in (held, also, first, second):
            os.close(fd)


def test_upload_pack_is_this_git_with_its_options(tmp_path: Path) -> None:
    runner = Git(tmp_path / "home", executable="/opt/a dir/git")
    assert runner.upload_pack() == shlex.join(["/opt/a dir/git", *GIT_OPTIONS, "upload-pack"])
    assert GIT_OPTIONS[-2:] == ("-c", "repack.writeBitmaps=false")
