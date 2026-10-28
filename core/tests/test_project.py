import os
import subprocess
from pathlib import Path

import pytest

from hivewise_core.project import normalise_project, normalise_remote, project_for_cwd


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # A remote, as a URL or scp-like, is normalised as normalise_remote does.
        ("git@github.com:acme/ledger", "github.com/acme/ledger"),
        ("https://ci-bot:tok3n@GitHub.com/acme/ledger.git", "github.com/acme/ledger"),
        # Anything else passes untouched: an id already normalised, and a folder name as
        # project_for_cwd gives it, case and suffix kept, so it still matches the brief.
        ("github.com/acme/ledger", "github.com/acme/ledger"),
        ("ledger", "ledger"),
        ("MyApp", "MyApp"),
        ("repo.git", "repo.git"),
    ],
)
def test_normalise_project_normalises_only_a_remote(given: str, expected: str) -> None:
    assert normalise_project(given) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:Acme/Repo.git", "github.com/acme/repo"),
        ("https://alice@github.com/acme/repo/", "github.com/acme/repo"),
        ("ssh://git@github.com:2222/acme/repo.git", "github.com/acme/repo"),
        ("file:///srv/git/repo.git", "srv/git/repo"),
        ("https://alice:hunter2@GitHub.com/acme/repo.git", "github.com/acme/repo"),
        ("Some/Local/Repo.git/", "some/local/repo"),
    ],
)
def test_normalise_remote(url: str, expected: str) -> None:
    assert normalise_remote(url) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # urlsplit raises on the unclosed bracket: the raw fallback still drops user info.
        ("https://ci-bot:tok3n@[git.example.com/acme/x.git", "https://[git.example.com/acme/x"),
        # No host at all: the same fallback.
        ("https://ci-bot:tok3n@/acme/x.git", "https:///acme/x"),
    ],
)
def test_normalise_remote_fallbacks_strip_user_info(url: str, expected: str) -> None:
    assert normalise_remote(url) == expected  # R42: a project is prompt data


@pytest.fixture
def isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the user's own git config out of every git call the test makes."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


def test_project_for_cwd_uses_folder_name_without_git(tmp_path: Path) -> None:
    folder = tmp_path / "billing-service"
    folder.mkdir()
    assert project_for_cwd(str(folder)) == "billing-service"


@pytest.mark.usefixtures("isolated_git")
def test_project_for_cwd_reads_origin(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    git("init", "-q", str(repo))
    git("-C", str(repo), "remote", "add", "origin", "git@github.com:acme/repo.git")
    assert project_for_cwd(str(repo)) == "github.com/acme/repo"


@pytest.mark.usefixtures("isolated_git")
def test_project_for_cwd_falls_back_to_folder_name_when_git_cannot_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_origin = tmp_path / "no-origin"
    git("init", "-q", str(no_origin))
    assert project_for_cwd(str(no_origin)) == "no-origin"  # git exits non-zero

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /nonexistent/hivewise\n")
    assert project_for_cwd(str(broken)) == "broken"

    def timed_out(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)

    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", timed_out)
        assert project_for_cwd(str(no_origin)) == "no-origin"

    monkeypatch.setenv("PATH", str(tmp_path / "no-bin"))  # git is not installed
    assert project_for_cwd(str(no_origin)) == "no-origin"


def test_project_for_cwd_none_and_missing_dir(tmp_path: Path) -> None:
    assert project_for_cwd(None) is None
    assert project_for_cwd("") is None
    assert project_for_cwd(str(tmp_path / "gone")) is None
