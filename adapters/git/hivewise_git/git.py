"""The one way the git store runs git.

Every git starts from an environment built from nothing but `PATH`, names its repository with
`--git-dir`, carries `GIT_OPTIONS`, sends its stderr to the null device and runs in a session of
its own, so a timeout stops its whole process group. No user or system configuration, hook,
signing key or inherited `GIT_DIR` reaches it, and no error quotes what git said.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
from collections.abc import Collection
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from hivewise_core.errors import ConfigError, StoreError

MIN_GIT: tuple[int, int] = (2, 54)
GIT_TIMEOUT = 120.0
IDENTITY_NAME = "Hivewise"
IDENTITY_EMAIL = "store@hivewise.invalid"
ZERO = "0" * 40
# fmt: off
GIT_OPTIONS: tuple[str, ...] = (
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.logAllRefUpdates=false",
    "-c", "core.fsmonitor=false",
    "-c", "commit.gpgSign=false",
    "-c", "gc.auto=0",
    "-c", "protocol.allow=never",
    "-c", "core.fsync=all",
    "-c", "core.fsyncMethod=fsync",
    "-c", "maintenance.auto=false",
    "-c", "repack.updateServerInfo=false",
    "-c", "gc.writeCommitGraph=false",
    "-c", "gc.cruftPacks=false",
    "-c", "fastimport.unpackLimit=0",  # every fast-import writes one pack, never a loose object
)
# fmt: on

_STOP_WAIT = 5.0
_VERSION = re.compile(rb"git version (\d+)\.(\d+)")


class GitError(StoreError):
    """A git process failed or timed out. The message names the subcommand and the status only,
    never git's output or an argument."""

    def __init__(self, command: str, returncode: int | None) -> None:
        status = "timeout" if returncode is None else str(returncode)
        super().__init__(f"git {command} failed ({status})")
        self.command = command
        self.returncode = returncode


class Done(NamedTuple):
    returncode: int
    stdout: bytes


def git_environment(home: Path) -> dict[str, str]:
    """The whole environment of every git: no variable of the process but `PATH` enters it."""
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "xdg"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": IDENTITY_NAME,
        "GIT_AUTHOR_EMAIL": IDENTITY_EMAIL,
        "GIT_COMMITTER_NAME": IDENTITY_NAME,
        "GIT_COMMITTER_EMAIL": IDENTITY_EMAIL,
        "LC_ALL": "C",
        "TZ": "UTC",
    }


def git_date(at: datetime) -> str:
    """Git's raw date for `at`, in UTC; a time before the epoch is the epoch."""
    return f"@{max(0, int(at.timestamp()))} +0000"


def _signal_group(pid: int, sig: signal.Signals) -> None:
    # The group may be gone (ESRCH), or on macOS hold only zombies, which killpg answers with
    # EPERM: either way nothing in it is left to stop.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Stop the process's whole group: SIGTERM first (git removes its lock files on it), then,
    after up to `_STOP_WAIT` seconds, SIGKILL for whatever is left; then reap the leader and
    close the pipes `communicate` left open."""
    _signal_group(process.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=_STOP_WAIT)
    _signal_group(process.pid, signal.SIGKILL)
    process.wait()
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            stream.close()


def _execute(
    argv: list[str],
    *,
    cwd: Path | None,
    env: dict[str, str],
    stdin: bytes | None,
    pass_fds: tuple[int, ...],
    timeout: float,
) -> Done | None:
    """Run one process in a session of its own; None when it timed out and was stopped."""
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        pass_fds=pass_fds,
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, _ = process.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    except BaseException:
        _stop(process)
        raise
    if timed_out:
        _stop(process)
        return None
    return Done(process.returncode, stdout)


class Git:
    """Runs git for the store. `hold` is a descriptor every git inherits (the store lock's)."""

    def __init__(
        self,
        home: Path,
        *,
        executable: str = "git",
        timeout: float = GIT_TIMEOUT,
        hold: int | None = None,
    ) -> None:
        self.home = home
        self.hold = hold
        self._executable = executable
        self._timeout = timeout

    def _pass_fds(self) -> tuple[int, ...]:
        return () if self.hold is None else (self.hold,)

    def run(
        self,
        repo: Path,
        *args: str,
        stdin: bytes | None = None,
        ok: Collection[int] = (0,),
        at: datetime | None = None,
    ) -> Done:
        """Run `git <args>` on the repository at `repo`, which must be absolute; a status not in
        `ok`, a timeout, or a failed start (status -1) is a `GitError` naming `args[0]`."""
        if not repo.is_absolute():
            raise ValueError("the repository path must be absolute")
        command = args[0]
        env = git_environment(self.home)
        if at is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = git_date(at)
        # A failed start (no executable, a repository directory that is gone, no descriptor
        # left) is an OSError whose message quotes a path; the GitError raised for it below,
        # outside the handler, carries none of it.
        failed = False
        try:
            done = _execute(
                [self._executable, f"--git-dir={repo}/.git", *GIT_OPTIONS, *args],
                cwd=repo,
                env=env,
                stdin=stdin,
                pass_fds=self._pass_fds(),
                timeout=self._timeout,
            )
        except OSError:
            failed = True
        if failed:
            raise GitError(command, -1)
        if done is None:
            raise GitError(command, None)
        if done.returncode not in ok:
            raise GitError(command, done.returncode)
        return done

    def version(self) -> tuple[int, int]:
        """Git's major and minor version; `ConfigError` when there is no git, or no version in
        its answer."""
        missing = False
        done: Done | None = None
        try:
            done = _execute(
                [self._executable, "version"],
                cwd=None,
                env=git_environment(self.home),
                stdin=None,
                pass_fds=self._pass_fds(),
                timeout=self._timeout,
            )
        except OSError:
            missing = True
        if missing:
            raise ConfigError("the git store needs the git executable")
        found = None if done is None or done.returncode != 0 else _VERSION.match(done.stdout)
        if found is None:
            raise ConfigError("the git executable did not report a version")
        return int(found.group(1)), int(found.group(2))

    def check_version(self) -> None:
        """`ConfigError` when git is missing, reports no version, or is older than `MIN_GIT`."""
        if self.version() < MIN_GIT:
            raise ConfigError(f"the git store needs git {MIN_GIT[0]}.{MIN_GIT[1]} or newer")
