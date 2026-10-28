"""Project resolution: which project a working directory belongs to."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

GIT_TIMEOUT_SECONDS = 5

# git's scp-like syntax, [user@]host:path, recognised only when no slash precedes the colon.
_SCP_LIKE = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>.*)$")
# The user info of a URL that urlsplit cannot take apart, as in scheme://user:token@...
_USER_INFO = re.compile(r"//[^/@]*@")


def _tidy(value: str) -> str:
    """Lowercase, then drop trailing slashes and one ``.git`` suffix."""
    return value.lower().rstrip("/").removesuffix(".git").rstrip("/")


def normalise_remote(url: str) -> str:
    """A git remote as ``host/path``: lowercase, no user info, port, ``.git`` or trailing slash.

    ``file://`` URLs become their path without the leading slash. A URL that does not parse,
    or names no host, is returned tidied the same way with its user info removed, since a
    project reaches the extract prompt (R42). A string that is neither a URL nor scp-like
    is returned lowercased with the same suffix and slash stripping.
    """
    url = url.strip()
    if "://" in url:
        try:
            parts = urlsplit(url)
            host = parts.hostname  # lowercased, without user info or port
        except ValueError:
            return _tidy(_USER_INFO.sub("//", url))
        if parts.scheme == "file":
            return _tidy(parts.path.lstrip("/"))
        if host:
            return _tidy(f"{host}/{parts.path.lstrip('/')}")
        return _tidy(_USER_INFO.sub("//", url))
    match = _SCP_LIKE.match(url)
    if match:
        return _tidy(f"{match['host']}/{match['path'].lstrip('/')}")
    return _tidy(url)


def normalise_project(project: str) -> str:
    """A project a person or a tool names, as a project is stored: a git remote, given as a
    URL or scp-like, normalised by `normalise_remote`; anything else untouched.

    An id already normalised (``host/path``) or a folder name, which `project_for_cwd`
    returns with its case and any ``.git`` kept, must still match what `kb brief` looks up,
    so only a value `normalise_remote` would read as a remote is changed.
    """
    remote = project.strip()
    if "://" in remote or _SCP_LIKE.match(remote):
        return normalise_remote(remote)
    return project


def project_for_cwd(cwd: str | None) -> str | None:
    """The normalised origin remote of a working directory, else the directory's own name.

    ``None`` when there is no such directory. Git is asked only when ``<cwd>/.git`` exists, and
    a git that is missing, slow or failing means the folder name is used instead.
    """
    if not cwd:
        return None
    folder = Path(cwd)
    try:
        if not folder.is_dir():
            return None
        has_git = (folder / ".git").exists()
    except OSError:  # a directory we may not look into
        return None
    if has_git:
        remote = _origin_url(folder)
        if remote:
            return normalise_remote(remote)
    return folder.name or None


def _origin_url(folder: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(folder), "config", "--get", "remote.origin.url"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None
