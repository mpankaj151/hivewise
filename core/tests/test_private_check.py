"""The private-material check, `release/private_check.py`: git through subprocess on tmp_path
repositories only; no network.

Every planted string is built by concatenation, so neither this module nor the tool matches
itself, and a failure message names a path, a line number, a commit id or a kind, never the
matched text."""

from __future__ import annotations

import hashlib
import itertools
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from release.private_check import (
    PUBLIC_BY_DESIGN,
    PUBLIC_HISTORY,
    Hit,
    PrivateListError,
    check_files,
    check_history,
    check_identities,
    check_merges,
    check_tree,
    control,
    entry_problems,
    identity_kinds,
    list_digest,
    list_key,
    main,
    private_list,
)

ROOT = Path(__file__).resolve().parents[2]
PLANTED = "zq" + "xplanted"  # the synthetic private string: the private list's entry 1
SECOND = "zq" + "xsecond"  # the private list's entry 2
TREE_ONLY = "zq" + "xmachine"  # the synthetic machine name: on the tree list only
HOME = "/Users/" + "someone" + "/x"  # a home no synthetic name owns
ADDRESS = "a.person@" + "corp-mail.io"  # an address off the example domains, on no list
HOST = "build01." + "corp"  # an internal hostname, on no list
OWN_ADDRESS = "me@" + "own-mail.io"  # the user's own address: on the public list
OWN_LOGIN = "own" + "login"  # the user's own home login: on the public list
PUBLIC = ("Public Name", "public@" + "example.test")
OTHER = ("Other Name", "other@" + "example.test")
REASON = "the control's line kept on purpose"
_BRANCHES = itertools.count(1)
_REPO_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """`tmp_path / "repo"`, made with `git init`. GIT_CONFIG_GLOBAL=os.devnull and
    GIT_CONFIG_NOSYSTEM=1, so no machine config is read. `tmp_path / "private.txt"` holds
    PLANTED and SECOND, in that order, and is named by HIVEWISE_PRIVATE_LIST; `tmp_path /
    "tree.txt"` holds TREE_ONLY and is named by HIVEWISE_TREE_LIST; `tmp_path / "public.txt"`
    holds OWN_ADDRESS and OWN_LOGIN and is named by HIVEWISE_PUBLIC_LIST; `tmp_path /
    "list.key"` holds 64 random hex digits and is named by HIVEWISE_LIST_KEY."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in _REPO_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    lists = {
        "HIVEWISE_PRIVATE_LIST": ("private.txt", f"{PLANTED}\n{SECOND}\n"),
        "HIVEWISE_TREE_LIST": ("tree.txt", f"{TREE_ONLY}\n"),
        "HIVEWISE_PUBLIC_LIST": ("public.txt", f"{OWN_ADDRESS}\n{OWN_LOGIN}\n"),
        "HIVEWISE_LIST_KEY": ("list.key", secrets.token_hex(32) + "\n"),
    }
    for variable, (name, content) in lists.items():
        (tmp_path / name).write_text(content)
        monkeypatch.setenv(variable, str(tmp_path / name))
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    return root


def git(repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
    """One git command in `repo` with the fixture's environment, captured; its stripped stdout."""
    done = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        env={**os.environ, **(env or {})},
    )
    if check:
        assert done.returncode == 0, f"git {args[0]} failed"
    return done.stdout.strip()


def _identity(author: tuple[str, str], committer: tuple[str, str]) -> dict[str, str]:
    return {
        "GIT_AUTHOR_NAME": author[0],
        "GIT_AUTHOR_EMAIL": author[1],
        "GIT_COMMITTER_NAME": committer[0],
        "GIT_COMMITTER_EMAIL": committer[1],
    }


def commit(
    repo: Path,
    files: dict[str, str | bytes],
    message: str = "m",
    *,
    author: tuple[str, str] = PUBLIC,
    committer: tuple[str, str] = PUBLIC,
    config: tuple[str, ...] = (),
) -> str:
    """Writes the files, `git add -A`, commits with the four GIT_AUTHOR_/GIT_COMMITTER_
    variables and any `-c` settings in `config`; returns the commit id."""
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content)
    git(repo, "add", "-A")
    settings = [part for setting in config for part in ("-c", setting)]
    git(repo, *settings, "commit", "-q", "-m", message, env=_identity(author, committer))
    return git(repo, "rev-parse", "HEAD")


def tag(repo: Path, name: str, message: str = "t", *, tagger: tuple[str, str] = PUBLIC) -> str:
    """`git tag -a`, the tagger set by GIT_COMMITTER_NAME and _EMAIL; returns the tag
    object's id."""
    git(
        repo,
        "tag",
        "-a",
        name,
        "-m",
        message,
        env={"GIT_COMMITTER_NAME": tagger[0], "GIT_COMMITTER_EMAIL": tagger[1]},
    )
    return git(repo, "rev-parse", f"refs/tags/{name}")


def merge(repo: Path, resolution: str, message: str) -> str:
    """Two branches change line 1 of c.md differently; their merge conflicts and is resolved to
    `resolution`, a line neither parent holds, then committed with `message`; returns its id."""
    commit(repo, {"c.md": "base\n"})
    home = git(repo, "branch", "--show-current")
    side = f"side-{next(_BRANCHES)}"
    git(repo, "checkout", "-q", "-b", side)
    commit(repo, {"c.md": "side\n"})
    git(repo, "checkout", "-q", home)
    commit(repo, {"c.md": "home\n"})
    git(repo, "merge", "-q", "--no-edit", side, env=_identity(PUBLIC, PUBLIC), check=False)
    (repo / "c.md").write_text(resolution + "\n")
    git(repo, "add", "c.md")
    git(repo, "commit", "-q", "-m", message, env=_identity(PUBLIC, PUBLIC))
    return git(repo, "rev-parse", "HEAD")


def _pair(field: str, value: tuple[str, str]) -> tuple[str, str]:
    """PUBLIC with `value`'s name or email in its place, as `field` names it."""
    return (value[0], PUBLIC[1]) if field.endswith("-name") else (PUBLIC[0], value[1])


def _in(field: str, value: tuple[str, str]) -> dict[str, tuple[str, str]]:
    role = field.split("-")[0]  # author or committer
    return {role: _pair(field, value)}


PLANTED_PAIR = (PLANTED, PLANTED + "@" + "example.test")


def planted_identity(field: str) -> dict[str, tuple[str, str]]:
    """The `author=` or `committer=` pair with PLANTED in the one named field."""
    return _in(field, PLANTED_PAIR)


def planted_pair(field: str) -> tuple[str, str]:
    """The tagger pair with PLANTED in the one named field."""
    return _pair(field, PLANTED_PAIR)


def other_in(field: str) -> dict[str, tuple[str, str]]:
    """The `author=` or `committer=` pair with OTHER's value in the one named field."""
    return _in(field, OTHER)


def other_pair(field: str) -> tuple[str, str]:
    """The tagger pair with OTHER's value in the one named field."""
    return _pair(field, OTHER)


def pin_line(repo: Path) -> str:
    """The `# private-list:` line for the fixture's private list as it is now."""
    entries = private_list(repo)
    digest = list_digest(entries, list_key(repo))
    return f"# private-list: {len(entries)} entries, hmac-sha256 {digest}"


def plant_everywhere(repo: Path) -> None:
    """PLANTED, HOME, ADDRESS and HOST in each place the tests above use, a path, a deleted path
    and a ref among them; TREE_ONLY in a tracked path, a line and a dirty path."""
    values = f"{PLANTED} {HOME} {ADDRESS} {HOST}"
    dashed = "-Users-" + "someone" + "-x"
    commit(
        repo,
        {
            "a.md": f"ok\n{values}\n",
            f"{PLANTED}/{HOST}/{dashed}/p.md": "ok\n",
            f"{TREE_ONLY}/t.md": f"{TREE_ONLY}\n",
        },
        f"subject {values}\n\nbody {values}\n",
        author=(f"{PLANTED} {HOME}", ADDRESS),
        committer=(f"{PLANTED} {HOME}", ADDRESS),
    )
    commit(repo, {f"gone-{PLANTED}-{HOST}.md": ""})
    git(repo, "rm", "-q", f"gone-{PLANTED}-{HOST}.md")
    commit(repo, {}, "gone")
    merge(repo, f"resolved {values}", f"Merge {values}")
    tag(repo, "v1", f"release {values}", tagger=(f"{PLANTED} {HOME}", ADDRESS))
    git(repo, "branch", f"feature/{PLANTED}-{HOST}")
    (repo / TREE_ONLY / "t.md").write_text(f"changed {TREE_ONLY}\n")  # a dirty path


def test_a_tree_line_and_a_tree_path_are_reported(repo: Path) -> None:
    commit(repo, {"a.md": f"ok\nsee {PLANTED}\nsee {HOME}\n", f"{PLANTED}/b.md": "ok\n"})
    hits = check_tree(repo)
    assert Hit("name:tree-line", "a.md:2", 1) in hits and Hit("home:tree-line", "a.md:3", 1) in hits
    assert Hit("name:tree-path", "#2", 1) in hits  # by its place, never by the path


def test_a_tracked_file_that_differs_from_head_is_reported(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    (repo / "a.md").write_text("changed\n")
    assert Hit("dirty", "a.md") in check_tree(repo)


def test_a_tracked_file_missing_on_disk_is_dirty_and_never_named(
    repo: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    commit(repo, {"a.md": "ok\n", f"{PLANTED}/b.md": "ok\n"})
    (repo / PLANTED / "b.md").unlink()
    assert Hit("dirty", "#1") in check_tree(repo)  # its place in `git diff --name-only -z HEAD`
    code = main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]])
    out = capfd.readouterr()
    assert code != 0 and PLANTED not in out.out + out.err


def test_a_patch_and_a_message_are_reported(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    sha = commit(repo, {"a.md": f"ok\n{PLANTED}\n"}, f"subject\n\nbody {HOME}\n")
    hits = check_history(repo, None)
    assert Hit("name:patch", f"{sha} a.md:2", 1) in hits
    assert Hit("home:message", f"{sha} message:3", 1) in hits


def test_a_path_only_the_history_holds_is_read(repo: Path) -> None:
    sha = commit(repo, {f"{PLANTED}/b.md": ""})  # an empty file: it adds no line
    git(repo, "rm", "-q", f"{PLANTED}/b.md")
    commit(repo, {}, "gone")
    assert Hit("name:patch-path", f"{sha} path#1", 1) in check_history(repo, None)


def test_a_merge_is_read_its_message_and_its_resolution(repo: Path) -> None:
    sha = merge(repo, f"resolved {PLANTED}", f"Merge {PLANTED}")
    hits = check_history(repo, None)
    assert Hit("name:message", f"{sha} message:1", 1) in hits
    assert Hit("name:patch", f"{sha} c.md:1", 1) in hits
    assert Hit("merge-line", f"{sha} c.md:1") in check_merges(repo, None)


def test_a_clean_merge_reports_its_side_commit_only(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    home = git(repo, "branch", "--show-current")
    git(repo, "checkout", "-q", "-b", "side")
    side = commit(repo, {"x.md": f"{PLANTED}\n"})
    git(repo, "checkout", "-q", home)
    commit(repo, {"b.md": "ok\n"})
    git(
        repo,
        "-c",
        "user.name=m",
        "-c",
        "user.email=m@" + "example.test",
        "merge",
        "-q",
        "--no-ff",
        "--no-edit",
        "side",
    )
    hits = [h for h in check_history(repo, None) if h.kind.startswith("name:")]
    # once, at the side commit; none at the merge
    assert hits == [Hit("name:patch", f"{side} x.md:1", 1)]


def test_a_blank_resolution_line_is_not_a_merge_line(repo: Path) -> None:
    merge(repo, "", "Merge")
    assert check_merges(repo, None) == []


@pytest.mark.parametrize(
    "field", ["author-name", "author-email", "committer-name", "committer-email"]
)
def test_every_commit_identity_field_is_read(repo: Path, field: str) -> None:
    # PLANTED in that one field: as the name, or as the local part of an example.test address
    sha = commit(repo, {"a.md": "ok\n"}, **planted_identity(field))
    assert Hit("name:identity", f"{sha} {field}", 1) in check_history(repo, None)


@pytest.mark.parametrize("field", ["tagger-name", "tagger-email"])
def test_an_annotated_tags_tagger_and_message_are_read(repo: Path, field: str) -> None:
    commit(repo, {"a.md": "ok\n"})
    sha = tag(repo, "v1", f"release {PLANTED}", tagger=planted_pair(field))
    hits = check_history(repo, None)
    assert Hit("name:identity", f"{sha} {field}", 1) in hits
    assert Hit("name:tag-message", f"{sha} message:1", 1) in hits


def test_a_ref_name_is_read_by_its_place(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    git(repo, "branch", f"feature/{PLANTED}")
    hits = [h for h in check_history(repo, None) if h.kind == "name:ref"]
    assert len(hits) == 1 and PLANTED not in hits[0].location


def test_since_reads_only_the_commits_after_it(repo: Path) -> None:
    first = commit(repo, {"a.md": f"{PLANTED}\n"})
    commit(repo, {"b.md": "ok\n"})
    assert check_history(repo, first) == [] and check_history(repo, None) != []
    home = git(repo, "branch", "--show-current")  # an orphan checkout leaves no @{-1}
    git(repo, "checkout", "-q", "--orphan", "side")
    elsewhere = commit(repo, {"c.md": "ok\n"})
    git(repo, "checkout", "-q", home)
    with pytest.raises(ValueError):
        check_history(repo, elsewhere)  # not an ancestor of HEAD


def test_a_synthetic_home_is_not_a_hit_and_a_longer_name_is(repo: Path) -> None:
    commit(
        repo,
        {
            "a.md": "/home/"
            + "dev"
            + "/x\n-Users-"
            + "dev"
            + "-work\n/home/"
            + "dev-"
            + "someone"
            + "/x\n"
        },
    )
    assert check_tree(repo) == [Hit("home:tree-line", "a.md:3", 1)]


def test_paths_git_would_quote_are_read(repo: Path) -> None:
    sha = commit(repo, {"dir é/t\tab.md": f"{PLANTED}\n", 'q"uote.md': f"{PLANTED}\n"})
    patched = [
        h
        for h in check_history(repo, None)
        if h.kind == "name:patch" and h.location.startswith(sha)
    ]
    assert len(patched) == 2
    assert len([h for h in check_tree(repo) if h.kind == "name:tree-line"]) == 2


def test_the_repository_config_cannot_hide_a_line(repo: Path) -> None:
    for key, value in (
        ("color.ui", "always"),
        ("color.diff", "always"),
        ("diff.noprefix", "true"),
        ("diff.external", "false"),
        ("core.quotePath", "true"),
    ):
        git(repo, "config", key, value)
    sha = commit(repo, {"a.md": f"{PLANTED}\n"})
    assert Hit("name:patch", f"{sha} a.md:1", 1) in check_history(repo, None)


def test_a_binary_file_is_read(repo: Path) -> None:
    sha = commit(repo, {"blob.bin": b"\x00\xff" + PLANTED.encode() + b"\n"})
    assert Hit("name:tree-line", "blob.bin:1", 1) in check_tree(repo)
    assert Hit("name:patch", f"{sha} blob.bin:1", 1) in check_history(repo, None)


def test_public_by_design_lines_are_subtracted_exactly(repo: Path) -> None:
    kept = f"kept {PLANTED}"
    sha = commit(
        repo,
        {
            "a.md": f"{kept}\n{kept}.\n",
            "b.md": f"{kept}\n",
            PUBLIC_BY_DESIGN: f"# {HOME}\na.md\t{kept}\tthe control's line kept on purpose\n",
        },
    )
    tree, history = check_tree(repo), check_history(repo, None)
    assert Hit("name:tree-line", "a.md:1", 1) not in tree
    assert Hit("name:tree-line", "a.md:2", 1) in tree
    assert Hit("name:tree-line", "b.md:1", 1) in tree  # only in its own file
    assert Hit("home:tree-line", f"{PUBLIC_BY_DESIGN}:1", 1) in tree  # the list's comments are read
    assert [
        h for h in tree if h.location == f"{PUBLIC_BY_DESIGN}:2"
    ] == []  # its line column is not
    assert Hit("name:patch", f"{sha} a.md:1", 1) not in history
    assert Hit("name:patch", f"{sha} a.md:2", 1) in history


@pytest.mark.parametrize(
    "entry",
    [
        f"a.md\tnot a line a.md holds\t{REASON}",  # matches nothing
        f"docs\tok\t{REASON}",  # a directory
        f"*.md\tok\t{REASON}",  # a pattern
        f"untracked.md\tok\t{REASON}",  # not tracked
        f"{PUBLIC_BY_DESIGN}\t# the list\t{REASON}",  # the list itself, naming a line it holds
        "a.md\tok\tshort",  # a reason under 10 characters
        "a.md\tok",  # two columns
    ],
)
def test_an_inexact_entry_fails(repo: Path, entry: str) -> None:
    commit(repo, {"a.md": "ok\n", "docs/x.md": "ok\n", PUBLIC_BY_DESIGN: f"# the list\n{entry}\n"})
    (repo / "untracked.md").write_text("ok\n")  # after the commit, so never added
    assert entry_problems(repo) == [Hit("list", f"{PUBLIC_BY_DESIGN}:2")]
    assert Hit("list", f"{PUBLIC_BY_DESIGN}:2") in check_tree(repo)


def test_two_entries_for_one_path_fail(repo: Path) -> None:
    commit(
        repo,
        {"a.md": "ok\nfine\n", PUBLIC_BY_DESIGN: f"a.md\tok\t{REASON}\na.md\tfine\t{REASON}\n"},
    )
    assert entry_problems(repo) == [Hit("list", f"{PUBLIC_BY_DESIGN}:2")]


def test_an_accepted_history_hit_is_subtracted_exactly(repo: Path) -> None:
    first = commit(repo, {"a.md": f"{PLANTED}\n{PLANTED}\n"})
    commit(
        repo,
        {
            "a.md": "ok\n",
            PUBLIC_HISTORY: f"{pin_line(repo)}\nname:patch\t{first} a.md:1\t1\t{REASON}\n",
        },
    )
    hits = check_history(repo, None)
    assert Hit("name:patch", f"{first} a.md:1", 1) not in hits  # that one hit only
    assert Hit("name:patch", f"{first} a.md:2", 1) in hits  # not its file, not its value
    assert [h for h in hits if h.kind == "list"] == []


@pytest.mark.parametrize(
    "entry",
    [
        "name:patch\t{first} a.md:9\t1\t" + REASON,  # names no hit
        "name:patch\t{first} a.md:1\t2\t" + REASON,  # names entry 2, which matched nothing there
        "dirty\ta.md\t0\t" + REASON,  # not a history kind
        "name:tree-line\ta.md:1\t1\t" + REASON,  # a tree kind: the tree is never exempted here
        "name:ref\tref#1\t1\t" + REASON,  # a ref's place moves: never accepted
        "name:patch\t{first} a.md:1\t1\tshort",  # a reason under 10 characters
        "name:patch\t{first} a.md:1\t" + REASON,  # three columns: no entry
    ],
)
def test_an_inexact_history_entry_fails(repo: Path, entry: str) -> None:
    first = commit(repo, {"a.md": f"{PLANTED}\n"})
    git(repo, "branch", f"feature/{PLANTED}")
    commit(repo, {PUBLIC_HISTORY: pin_line(repo) + "\n" + entry.format(first=first) + "\n"})
    assert Hit("list", f"{PUBLIC_HISTORY}:2") in check_history(repo, None)


def test_a_tree_list_entry_is_read_in_the_tree_only(repo: Path) -> None:
    commit(repo, {"a.md": f"{TREE_ONLY}\n"}, f"subject {TREE_ONLY}")
    # the tree list's places follow the private list's
    assert Hit("name:tree-line", "a.md:1", 3) in check_tree(repo)
    assert check_history(repo, None) == []  # public in the history (ruling M5c-R10-3)


@pytest.mark.parametrize(
    "field", ["author-name", "author-email", "committer-name", "committer-email"]
)
def test_identities_allow_only_the_public_identity(repo: Path, field: str) -> None:
    base = commit(repo, {"a.md": "ok\n"}, author=OTHER, committer=OTHER)  # before `since`: not read
    commit(repo, {"b.md": "ok\n"})
    assert check_identities(repo, base, *PUBLIC) == []
    sha = commit(repo, {"c.md": "ok\n"}, **other_in(field))  # OTHER's value in that one field
    assert check_identities(repo, base, *PUBLIC) == [Hit("not-public", f"{sha} {field}")]


@pytest.mark.parametrize("field", ["tagger-name", "tagger-email"])
def test_the_tagger_must_be_the_public_identity(repo: Path, field: str) -> None:
    base = commit(repo, {"a.md": "ok\n"})
    commit(repo, {"b.md": "ok\n"})
    sha = tag(repo, "v1", tagger=other_pair(field))
    assert check_identities(repo, base, *PUBLIC) == [Hit("not-public", f"{sha} {field}")]


def test_a_header_beyond_the_identity_is_reported(repo: Path) -> None:
    base = commit(repo, {"a.md": "ok\n"})
    # an `encoding` header
    sha = commit(repo, {"b.md": "ok\n"}, config=("i18n.commitEncoding=ISO-8859-1",))
    assert [h for h in check_identities(repo, base, *PUBLIC) if h.location.startswith(sha)] == [
        Hit("header", f"{sha} header#5")  # tree, parent, author, committer, then encoding
    ]


@pytest.mark.parametrize(
    "content",
    [b"", b"ab\n", b"a\n\nb\n", b" padded\n", b"\xef\xbb\xbfentry\n", b"entry\r\n"],
)
def test_an_unsafe_private_list_is_refused(repo: Path, tmp_path: Path, content: bytes) -> None:
    (tmp_path / "private.txt").write_bytes(content)
    with pytest.raises(PrivateListError):
        private_list(repo)


def test_a_list_inside_the_repository_or_unnamed_is_refused(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "private.txt").write_text(PLANTED + "\n")
    monkeypatch.setenv("HIVEWISE_PRIVATE_LIST", str(repo / "private.txt"))
    with pytest.raises(PrivateListError):
        private_list(repo)
    monkeypatch.delenv("HIVEWISE_PRIVATE_LIST")
    with pytest.raises(PrivateListError):
        private_list(repo)


def test_a_list_inside_another_worktree_of_the_repository_is_refused(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(repo, {"a.md": "ok\n"})
    other = tmp_path / "other-worktree"
    git(repo, "worktree", "add", "-q", str(other))
    (other / "private.txt").write_text(PLANTED + "\n")
    monkeypatch.setenv("HIVEWISE_PRIVATE_LIST", str(other / "private.txt"))
    with pytest.raises(PrivateListError):
        private_list(repo)


def test_the_module_runs_as_python_m(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    run = [sys.executable, "-m", "release.private_check"]
    kinds = subprocess.run(
        [*run, "--identity-kinds", "--repo", str(repo)],
        cwd=ROOT,
        env=dict(os.environ),
        capture_output=True,
        text=True,
    )
    assert kinds.returncode == 0 and "noreply: " in kinds.stdout
    commit(repo, {"b.md": f"{PLANTED}\n"})
    found = subprocess.run(
        [*run, "--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]],
        cwd=ROOT,
        env=dict(os.environ),
        capture_output=True,
        text=True,
    )
    assert found.returncode == 1 and PLANTED not in found.stdout + found.stderr


def test_main_never_prints_what_it_found(repo: Path, capfd: pytest.CaptureFixture[str]) -> None:
    plant_everywhere(repo)
    code = main(
        [
            "--repo",
            str(repo),
            "--public-name",
            PUBLIC[0],
            "--public-email",
            PUBLIC[1],
            "--checks",
            "tree,history,identities,merges",
        ]
    )
    out = capfd.readouterr()  # file descriptors 1 and 2: a child git's output too
    leaked = any(
        s.casefold() in (out.out + out.err).casefold()
        for s in (PLANTED, TREE_ONLY, "someone", "corp-mail", "build01")
    )
    assert not leaked
    assert code == 1 and "name:patch: " in out.out and "home:message: " in out.out


def test_main_passes_a_clean_repository(repo: Path, capfd: pytest.CaptureFixture[str]) -> None:
    commit(repo, {"a.md": "ok\n"})
    assert main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 0
    assert "scanned: 1 commits, 0 tags, 1 files" in capfd.readouterr().out


def test_main_refuses_a_list_entry_the_public_identity_holds(repo: Path, tmp_path: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    (tmp_path / "private.txt").write_text("public\n")
    assert main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 2


def test_main_stops_when_its_control_misses(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit(repo, {"a.md": "ok\n"})
    monkeypatch.setattr("release.private_check.home_owners", lambda text: frozenset())
    assert main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 3


def test_identity_kinds_counts_without_naming(
    repo: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    commit(repo, {"a.md": "ok\n"})
    commit(
        repo,
        {"b.md": "ok\n"},
        author=("someone", "1+" + "someone@" + "users.noreply.github.com"),
    )
    commit(repo, {"c.md": "ok\n"}, author=("bot", "2+" + "app[bot]@" + "users.noreply.github.com"))
    assert identity_kinds(repo) == {"noreply": 1, "bot": 1, "other": 1}
    assert main(["--identity-kinds", "--repo", str(repo)]) == 0
    assert "@" not in capfd.readouterr().out


# Ruling M5c-R11-1: one accepted entry names exactly one list entry, the list is append-only,
# and the generic shapes run over the history.


def test_two_list_entries_at_one_location_are_two_hits(repo: Path) -> None:
    sha = commit(repo, {"a.md": f"{PLANTED} and {SECOND}\n"})
    hits = check_history(repo, None)
    assert Hit("name:patch", f"{sha} a.md:1", 1) in hits
    assert Hit("name:patch", f"{sha} a.md:1", 2) in hits
    commit(repo, {PUBLIC_HISTORY: f"{pin_line(repo)}\nname:patch\t{sha} a.md:1\t1\t{REASON}\n"})
    hits = check_history(repo, None)
    assert Hit("name:patch", f"{sha} a.md:1", 1) not in hits
    assert Hit("name:patch", f"{sha} a.md:1", 2) in hits  # the second name needs its own entry


def test_main_says_how_many_entries_matched_at_a_location(
    repo: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    sha = commit(repo, {"a.md": f"{PLANTED} and {SECOND}\n"})
    main(
        [
            "--repo",
            str(repo),
            "--public-name",
            PUBLIC[0],
            "--public-email",
            PUBLIC[1],
            "--checks",
            "history",
        ]
    )
    out = capfd.readouterr().out
    assert f"name:patch {sha} a.md:1 entry 1, 2 at this location" in out
    assert f"name:patch {sha} a.md:1 entry 2, 2 at this location" in out


@pytest.mark.parametrize(
    "changed, refused",
    [
        ([SECOND, PLANTED], True),  # reordered
        ([PLANTED], True),  # an entry removed
        ([PLANTED, "zq" + "xother", SECOND], True),  # an entry inserted before the pinned end
        ([PLANTED, SECOND, "zq" + "xthird"], False),  # appended: allowed
    ],
)
def test_the_private_list_is_append_only(
    repo: Path, tmp_path: Path, changed: list[str], refused: bool
) -> None:
    sha = commit(repo, {"a.md": f"{PLANTED}\n"})
    commit(repo, {PUBLIC_HISTORY: f"{pin_line(repo)}\nname:patch\t{sha} a.md:1\t1\t{REASON}\n"})
    (tmp_path / "private.txt").write_text("".join(f"{e}\n" for e in changed))
    if refused:
        with pytest.raises(PrivateListError):
            check_history(repo, None)
        assert (
            main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]])
            == 2
        )
    else:
        assert Hit("name:patch", f"{sha} a.md:1", 1) not in check_history(repo, None)


def test_the_pin_is_keyed_and_never_the_text(
    repo: Path, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    entries = (PLANTED, SECOND)
    one, other = b"k" * 32, b"j" * 32
    assert list_digest(entries, one) != list_digest(entries, other)
    assert list_digest(entries, one) != hashlib.sha256("\n".join(entries).encode()).hexdigest()
    assert main(["--list-digest", "--repo", str(repo)]) == 0
    out = capfd.readouterr().out
    assert re.fullmatch(r"# private-list: 2 entries, hmac-sha256 [0-9a-f]{64}\n", out)
    assert PLANTED not in out and SECOND not in out


@pytest.mark.parametrize("content", [b"", b"short-key\n"])
def test_a_short_key_or_one_inside_the_repository_is_refused(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    (tmp_path / "list.key").write_bytes(content)
    with pytest.raises(PrivateListError):
        list_key(repo)
    (repo / "list.key").write_text("ab" * 32 + "\n")
    monkeypatch.setenv("HIVEWISE_LIST_KEY", str(repo / "list.key"))
    with pytest.raises(PrivateListError):
        list_key(repo)


@pytest.mark.parametrize("value, kind", [(ADDRESS, "address"), (HOST, "host"), (HOME, "home")])
def test_each_shape_is_found_in_a_patch_a_message_and_a_merge(
    repo: Path, value: str, kind: str
) -> None:
    commit(repo, {"a.md": "ok\n"})
    patched = commit(repo, {"b.md": f"see {value}\n"})
    messaged = commit(repo, {"d.md": "ok\n"}, f"see {value}")
    merged = merge(repo, f"resolved {value}", "Merge")
    hits = check_history(repo, None)
    assert Hit(f"{kind}:patch", f"{patched} b.md:1", 1) in hits
    assert Hit(f"{kind}:message", f"{messaged} message:1", 1) in hits
    # a line only the merge's resolution holds
    assert Hit(f"{kind}:patch", f"{merged} c.md:1", 1) in hits


def test_two_matches_of_a_shape_at_one_location_are_two_hits(repo: Path) -> None:
    other = "b.person@" + "corp-mail.io"
    sha = commit(repo, {"a.md": f"{ADDRESS} and {other}\n"})
    commit(repo, {PUBLIC_HISTORY: f"# accepted\naddress:patch\t{sha} a.md:1\t1\t{REASON}\n"})
    hits = check_history(repo, None)
    assert Hit("address:patch", f"{sha} a.md:1", 1) not in hits
    assert Hit("address:patch", f"{sha} a.md:1", 2) in hits


def test_an_address_in_an_identity_is_read(repo: Path) -> None:
    sha = commit(repo, {"a.md": "ok\n"}, author=("Some One", ADDRESS))
    assert Hit("address:identity", f"{sha} author-email", 1) in check_history(repo, None)


def test_only_the_users_own_data_and_this_machines_names_are_subtracted(
    repo: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    sha = commit(
        repo,
        {
            "a.md": f"{OWN_ADDRESS}\n{OWN_ADDRESS}x\n/Users/{OWN_LOGIN}/x\n"
            f"/Users/{OWN_LOGIN}2/x\n{TREE_ONLY}.lan\n"
            + "other."
            + "lan\n"
            + TREE_ONLY
            + ".acme."
            + "corp\n"
        },
        author=("Me", OWN_ADDRESS),
    )
    git(repo, "rm", "-q", "a.md")
    commit(repo, {}, "gone")  # the tree holds none of it: the history alone is read here
    hits = check_history(repo, None)
    # the one-character-longer forms, another host, and the machine's name under a domain
    assert sorted(h.location for h in hits) == [
        f"{sha} a.md:2",
        f"{sha} a.md:4",
        f"{sha} a.md:6",
        f"{sha} a.md:7",
    ]
    main(
        [
            "--repo",
            str(repo),
            "--public-name",
            PUBLIC[0],
            "--public-email",
            PUBLIC[1],
            "--checks",
            "history",
        ]
    )
    out = capfd.readouterr().out
    assert "address (public by Decision 3): 2" in out  # the patch line and the author
    assert "home (public by Decision 3): 1" in out and "host (public by Decision 3): 1" in out


@pytest.mark.parametrize("own_is_public", [True, False])
def test_a_shapes_entry_is_counted_before_any_subtraction(
    repo: Path, tmp_path: Path, own_is_public: bool
) -> None:
    if not own_is_public:
        (tmp_path / "public.txt").write_text(f"{OWN_LOGIN}\n")  # OWN_ADDRESS off the public list
    sha = commit(repo, {"a.md": f"{OWN_ADDRESS} {ADDRESS}\n"})
    commit(repo, {PUBLIC_HISTORY: f"# accepted\naddress:patch\t{sha} a.md:1\t2\t{REASON}\n"})
    hits = check_history(repo, None)
    assert [h for h in hits if h.kind == "list"] == []  # entry 2 is ADDRESS either way
    assert [h for h in hits if h.location.startswith(sha)] == (
        [] if own_is_public else [Hit("address:patch", f"{sha} a.md:1", 1)]  # never ADDRESS
    )


def test_a_fixture_set_clears_an_address_or_host_in_its_own_file_only(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "release.private_check.ADDRESS_FIXTURES",
        {"fx.md": ("a control", frozenset({"corp-mail.io", HOST}))},
    )
    sha = commit(repo, {"fx.md": f"{ADDRESS} {HOST}\n", "other.md": f"{ADDRESS} {HOST}\n"})
    hits = {h for h in check_history(repo, None) if h.location.startswith(sha)}
    assert hits == {
        Hit("address:patch", f"{sha} other.md:1", 1),
        Hit("host:patch", f"{sha} other.md:1", 1),
    }


def test_an_accepted_merge_line_is_subtracted(repo: Path) -> None:
    sha = merge(repo, "resolved plainly", "Merge")
    assert check_merges(repo, None) == [Hit("merge-line", f"{sha} c.md:1")]
    commit(repo, {PUBLIC_HISTORY: f"# accepted\nmerge-line\t{sha} c.md:1\t0\t{REASON}\n"})
    assert check_merges(repo, None) == []


def test_a_path_holding_a_tree_list_entry_is_never_named(repo: Path) -> None:
    sha = commit(repo, {f"{TREE_ONLY}/a.md": f"{PLANTED}\n"})
    assert Hit("name:tree-path", "#1", 3) in check_tree(repo)
    # never the path itself
    assert Hit("name:patch", f"{sha} path#1:1", 1) in check_history(repo, None)


def test_a_dumped_file_is_read_for_each_kind(
    repo: Path, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    dump = tmp_path / "dump"
    (dump / "pr-1").mkdir(parents=True)
    (dump / "pr-1" / "body.txt").write_text(
        f"{PLANTED}\n{ADDRESS}\n{HOST}\n{HOME}\n{OWN_ADDRESS}\n{TREE_ONLY}.lan\n"
    )
    assert check_files(dump) == [
        Hit("name:file", "pr-1/body.txt:1", 1),
        Hit("address:file", "pr-1/body.txt:2", 1),
        Hit("host:file", "pr-1/body.txt:3", 1),
        Hit("home:file", "pr-1/body.txt:4", 1),
    ]
    assert main(["--files", str(dump), "--repo", str(repo)]) == 1
    # CHECK's identity options are accepted and ignored by this form (Task 14 Step 5)
    assert (
        main(
            [
                "--files",
                str(dump),
                "--repo",
                str(repo),
                "--public-name",
                PUBLIC[0],
                "--public-email",
                PUBLIC[1],
            ]
        )
        == 1
    )
    out = capfd.readouterr()
    assert not any(v in out.out + out.err for v in (PLANTED, "corp-mail", "build01", "someone"))


def test_the_control_finds_everything_it_plants(repo: Path) -> None:
    assert control((PLANTED,), (TREE_ONLY,)) == []


def _control_repo_config(
    monkeypatch: pytest.MonkeyPatch, *, ignore_no_ff: bool = False
) -> list[bool]:
    """`merge.ff=only` set in the control's own throwaway repository, right after its `init`
    (never in any global config), with each `_history` call's answer to whether `HEAD^2`
    resolves there recorded in the list returned. With `ignore_no_ff`, a merge's `--no-ff` is
    dropped, as a git that honoured the config over the flag would, so no merge is made."""
    import release.private_check as checker

    real_git, real_history = checker._git, checker._history
    merged: list[bool] = []

    def git(repo: Path, *args: str | bytes, **kwargs: Any) -> bytes:
        if ignore_no_ff and "merge" in args:
            args = tuple(arg for arg in args if arg != "--no-ff")
        out = real_git(repo, *args, **kwargs)
        if "init" in args:
            real_git(repo, "config", "--local", "merge.ff", "only")
        return out

    def history(repo: Path, *args: Any, **kwargs: Any) -> Any:
        done = checker._run(repo, ["rev-parse", "--verify", "-q", "HEAD^2"])
        merged.append(done.returncode == 0)
        return real_history(repo, *args, **kwargs)

    monkeypatch.setattr(checker, "_git", git)
    monkeypatch.setattr(checker, "_history", history)
    return merged


def test_the_control_plants_its_merge_under_merge_ff_only(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = _control_repo_config(monkeypatch)
    assert control((PLANTED,), (TREE_ONLY,)) == []
    assert merged == [True]  # the planted merge is a merge, whatever the config says


def test_the_control_reports_a_merge_it_could_not_plant(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = _control_repo_config(monkeypatch, ignore_no_ff=True)
    assert "merge" in control((PLANTED,), (TREE_ONLY,))
    assert merged == [False]  # the control: no merge was made


def test_main_refuses_an_entry_on_both_the_private_and_the_public_list(
    repo: Path, tmp_path: Path
) -> None:
    commit(repo, {"a.md": "ok\n"})
    (tmp_path / "public.txt").write_text(f"{OWN_ADDRESS}\n{OWN_LOGIN}\n{PLANTED}\n")
    assert main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 2
