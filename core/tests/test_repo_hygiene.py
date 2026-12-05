"""Repository hygiene: no tracked file names a real home directory, holds an address off the
example domains or an internal host, or cannot be read, and the local state a checkout makes is
ignored by the root `.gitignore`.

A failure here names a file and a line number, never the matched text: a CI log is public."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest

from release.private_check import (
    ADDRESS_FIXTURES,
    EMAIL,
    INTERNAL_HOST,
    PUBLIC_BY_DESIGN,
    REAL_DOMAINS,
    entry_problems,
    names_a_home,
    public_by_design,
    synthetic_address,
    synthetic_host,
)

ROOT = Path(__file__).resolve().parents[2]
# Tracked files that are not UTF-8 text, each with why. None at c27d01e.
BINARY_FILES: dict[str, str] = {}
# The only paths release/public-by-design.txt may name: Decision 11's keep-the-URL answer.
# Task 13 adds "SECURITY.md" under Decision 9's option B. A new path is a change to this
# line, which the controller approves.
PUBLIC_BY_DESIGN_PATHS = frozenset({"NOTICE", "core/NOTICE", "connectors/NOTICE"})


def _tracked() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True)
    return [ROOT / name for name in out.stdout.decode().split("\0") if name]


def _text(path: Path) -> str | None:
    """The file as UTF-8 text; None when it cannot be read or decoded."""
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _name(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _read_columns(line: str) -> str:
    """A line of PUBLIC_BY_DESIGN as the scanners read it: a comment or a malformed line whole,
    an entry's path and reason columns only (its line column equals a line of its own file,
    which `entry_problems` proves, and is read there)."""
    columns = line.split("\t")
    if line.startswith("#") or len(columns) != 3:
        return line
    return f"{columns[0]}\t{columns[2]}"


def _walk(paths: Iterable[Path], found: Callable[[str, str], bool]) -> list[str]:
    """`<file>:<line>` for each line `found(line, file)` is true of, and `<file>:0` when it is
    true of the file's own path. A line equal to one of its own file's `public_by_design(ROOT)`
    lines is skipped; in PUBLIC_BY_DESIGN itself each line is read as `_read_columns` reads it."""
    kept = public_by_design(ROOT)
    hits: list[str] = []
    for path in paths:
        name = _name(path)
        if found(name, name):
            hits.append(f"{name}:0")
        text = _text(path)
        if text is None:
            continue  # `unreadable` reports it
        own = kept.get(name, frozenset())
        for number, line in enumerate(text.split("\n"), 1):
            if line in own:
                continue
            if found(_read_columns(line) if name == PUBLIC_BY_DESIGN else line, name):
                hits.append(f"{name}:{number}")
    return hits


def unreadable(paths: Iterable[Path]) -> list[str]:
    """`<file>:0` for each file `_text` cannot read that BINARY_FILES does not name. A file
    no check can read is never passed over in silence."""
    return [
        f"{_name(path)}:0"
        for path in paths
        if _name(path) not in BINARY_FILES and _text(path) is None
    ]


def home_hits(paths: Iterable[Path]) -> list[str]:
    """`<file>:<line>` for each line `names_a_home` holds, and `<file>:0` when the file's own
    path, relative to ROOT, names one. A line equal to one of its own file's
    `public_by_design(ROOT)` lines is skipped. In PUBLIC_BY_DESIGN itself each comment line is
    read whole and each entry's path and reason columns are read; only the line column, which
    `entry_problems` proves equals a line of its own file, is skipped."""
    return _walk(paths, lambda text, name: names_a_home(text))


def address_hits(paths: Iterable[Path]) -> list[str]:
    """`<file>:<line>` for each line holding an `EMAIL` match that `synthetic_address(address,
    <the file's path relative to ROOT>)` does not clear: the same rule `release/private_check.py`
    applies to every revision in the history. Skips and reads as home_hits does."""
    return _walk(
        paths,
        lambda text, name: any(
            not synthetic_address(match.group(0), name) for match in EMAIL.finditer(text)
        ),
    )


def host_hits(paths: Iterable[Path]) -> list[str]:
    """`<file>:<line>` for each line holding an `INTERNAL_HOST` match that `synthetic_host(host,
    <the file's path relative to ROOT>)` does not clear: the rule `check_history` applies to every
    revision. Skips and reads as home_hits does."""
    return _walk(
        paths,
        lambda text, name: any(
            not synthetic_host(match.group(0), name) for match in INTERNAL_HOST.finditer(text)
        ),
    )


def test_no_tracked_file_names_a_real_home_directory() -> None:
    hits = home_hits(_tracked())
    assert hits == []  # paths and line numbers only: a CI log is public


def test_no_tracked_file_holds_an_address_off_the_example_domains() -> None:
    assert address_hits(p for p in _tracked() if p.name != "uv.lock") == []


def test_no_tracked_file_holds_an_internal_host() -> None:
    assert host_hits(_tracked()) == []


def test_every_tracked_file_can_be_read() -> None:
    assert unreadable(_tracked()) == []


def test_the_checks_can_find_what_they_look_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    monkeypatch.setattr(
        "release.private_check.ADDRESS_FIXTURES",
        {"planted.md": ("a control", frozenset({"b.com", "db." + "internal"}))},
    )
    planted = tmp_path / "planted.md"
    planted.write_text(
        "see /Users/" + "someone" + "/notes\n"  # 1: a path
        "in ~/.claude/projects/-Users-" + "someone" + "-work/x\n"  # 2: the dash form
        "mail a@" + "b.com\n"  # 3: this file's listed domain
        "mail a.person@" + "corp-mail.io\n"  # 4: an address it does not list
        "mail A.Person@" + "Corp-Mail.IO\n"  # 5: the same, in capitals
        "clone git@" + "github.com:acme/kb.git\n"  # 6: an scp-style remote
        "mail someone@" + "github.com\n"  # 7: not the remote's user
        "see /home/" + "dev-" + "someone" + "/x\n"  # 8: a synthetic name, then a dash
        "kept /Users/" + "someone" + " at kept@" + "corp-mail.io\n"  # 9: public by design
        "kept /Users/" + "someone" + " at kept@" + "corp-mail.io.\n"  # 10: not that line exactly
        "on build01." + "corp\n"  # 11: a host it does not list
        "on db." + "internal:5432\n"  # 12: this file's listed host
        "on deploy." + "internal.example.com\n"  # 13: under an example suffix
    )
    kept = "kept /Users/" + "someone" + " at kept@" + "corp-mail.io"
    other = tmp_path / "other.md"
    other.write_text(kept + "\n")  # line 9 exactly, in a file with no entry of its own
    (tmp_path / "release").mkdir()
    listed = tmp_path / "release" / "public-by-design.txt"
    listed.write_text(
        "# a control from /Users/" + "someone" + "/x\n"  # 1: a comment is read
        f"planted.md\t{kept}\tkept on purpose, ask x@" + "corp-mail.io\n"  # 2: a reason is read
    )
    named = tmp_path / ("-Users-" + "someone" + "-work") / "notes.md"
    named.parent.mkdir()
    named.write_text("nothing here\n")
    blob = tmp_path / "blob.bin"
    blob.write_bytes(b"\xff\xfe\x00")
    assert home_hits([planted, named, other, listed]) == [
        "planted.md:1",
        "planted.md:2",
        "planted.md:8",
        "planted.md:10",
        f"{named.relative_to(tmp_path)}:0",
        "other.md:1",
        "release/public-by-design.txt:1",
    ]
    assert address_hits([planted, other, listed]) == [
        "planted.md:4",
        "planted.md:5",
        "planted.md:7",
        "planted.md:10",
        "other.md:1",
        "release/public-by-design.txt:2",
    ]
    assert host_hits([planted, other, listed]) == ["planted.md:11"]
    assert unreadable([planted, blob]) == ["blob.bin:0"]


def test_every_public_by_design_entry_is_exact_and_says_why() -> None:
    # exact, tracked, no pattern, not the list, one per path, a reason
    assert entry_problems(ROOT) == []
    assert set(public_by_design(ROOT)) == PUBLIC_BY_DESIGN_PATHS


def test_every_address_fixture_is_exact_and_says_why() -> None:
    for name, (why, held) in ADDRESS_FIXTURES.items():
        text = (ROOT / name).read_text(encoding="utf-8").lower()
        assert len(why) >= 10 and held
        assert [entry for entry in held if entry not in text] == []  # no entry the file lacks
        assert not held & REAL_DOMAINS  # a real domain is exempted one address at a time
    for name, why in BINARY_FILES.items():
        assert (ROOT / name).is_file() and len(why) >= 10


@pytest.mark.parametrize("path", [".superpowers/x", ".claude/x", "device.key", "enrolment.json"])
def test_local_state_is_ignored_by_the_root_file(path: str) -> None:
    found = subprocess.run(
        ["git", "check-ignore", "-v", path], cwd=ROOT, capture_output=True, text=True
    )
    assert found.returncode == 0
    # the root file's own rule: not a nested .gitignore, and not a personal ignore file
    assert found.stdout.startswith(".gitignore:")
