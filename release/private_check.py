"""The private-material check (Task 14 runs it; the hygiene test imports its shapes).

Standard library only. It never prints a list entry, a matched line, a name or an email: each
hit is a kind, a location (a path, a line number, a commit id or a place) and an entry number.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

PRIVATE_LIST_ENV = "HIVEWISE_PRIVATE_LIST"  # names the private list: a file outside the repository
TREE_LIST_ENV = "HIVEWISE_TREE_LIST"  # names the tree-only list: a file outside the repository
# names the public list: the user's own addresses and home login(s)
PUBLIC_LIST_ENV = "HIVEWISE_PUBLIC_LIST"
LIST_KEY_ENV = "HIVEWISE_LIST_KEY"  # names the local key of the private list's pin
PUBLIC_BY_DESIGN = "release/public-by-design.txt"
PUBLIC_HISTORY = "release/public-history.txt"
SYNTHETIC_HOMES = frozenset({"dev", "priya", "alice", "runner", "..."})
# A home directory as a path (/Users/<name>) and as agent tools write one into a directory
# name (-Users-<name>-…). In the path form the name ends at a slash, so a login with a dash
# is read whole; only in the dash form does it end at a dash.
HOME_PATH = re.compile(r"/(?:Users|home)/([A-Za-z0-9._-]+)")
HOME_DASHED = re.compile(r"-(?:Users|home)-([A-Za-z0-9._]+)")
# The generic shapes, read in the tree by the hygiene test and in the history by this tool
# (ruling M5c-R11-1). Moved here from the hygiene test, which imports them.
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
# The whole dotted name that holds an internal, corp or lan label, so a name that goes on
# under an example suffix is read whole and cleared by synthetic_host.
INTERNAL_HOST = re.compile(
    r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:internal|corp|lan)(?:\.[A-Za-z0-9-]+)*\b",
    re.IGNORECASE,
)
# Domains reserved for examples (RFC 2606, RFC 6761).
EXAMPLE_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "example.test",
    "example.invalid",
    "hivewise.invalid",
)
EXAMPLE_SUFFIXES = (
    ".test",
    ".invalid",
    ".example",
    ".example.com",
    ".example.org",
    ".example.net",
    ".example.test",
)
# Allowed in any file: the two no-reply senders of a commit trailer, and the user of an
# scp-style remote (git@github.com:owner/repo), which is no mailbox.
ALLOWED_ADDRESSES = frozenset({"noreply@anthropic.com", "noreply@github.com", "git@github.com"})
# file -> (why, what it may hold). Never a whole file: any other address or host in a listed
# file is still reported. An entry is a made-up domain ("b.com") or a whole internal host
# as INTERNAL_HOST reads it ("db." + "internal"), or, for a domain real people have mail at,
# one whole address ("alice@" + "github.com"). All lowercase. Every address and host literal
# in this module and in both test modules is written by concatenation, so none matches itself.
ADDRESS_FIXTURES: dict[str, tuple[str, frozenset[str]]] = {
    "core/tests/test_privacy_redact.py": (
        "the email rule's own cases",
        frozenset(
            {
                "b.com",
                "y.com",
                "b.co",
                "bb.cc",
                "gg.hh",
                "b..com",
                "-b.com",
                "b.cd.ef-gh.ij",
                "db." + "internal",
            }
        ),
    ),
    "evals/hivewise_evals/corpus/expectations.jsonl": (
        "the corpus expectation that quotes the planted DSN's host",
        frozenset({"db." + "internal"}),
    ),
    "docs/superpowers/plans/2026-11-28-hivewise-m5c-release.md": (
        "this plan's own examples of the internal-host shape",
        frozenset({"db." + "internal"}),
    ),
    "core/tests/test_project.py": (
        "the remote-normalising cases' URL userinfo",
        frozenset({"tok3n@" + "github.com", "alice@" + "github.com", "hunter2@" + "github.com"}),
    ),
    "evals/hivewise_evals/privacy/planted.jsonl": (
        "the privacy eval's planted token and DSN host",
        frozenset({"ghp_fakegithub" + "0000synthetic11@" + "github.com", "db." + "internal"}),
    ),
    "evals/hivewise_evals/corpus/memory/reporting-job.md": (
        "the corpus memory's planted DSN host",
        frozenset({"db." + "internal"}),
    ),
    "docs/superpowers/followups/2026-11-21-m5a-deferred.md": (
        "the M5a record quoting the email rule's cases",
        frozenset({"b.com", "y.com"}),
    ),
    "docs/superpowers/plans/2026-11-21-hivewise-m5-release.md": (
        "the M5 plan quoting the email rule's cases",
        frozenset({"b.com", "y.com"}),
    ),
    "docs/superpowers/plans/2026-11-22-hivewise-m5b-git.md": (
        "the M5b plan quoting the email rule's cases",
        frozenset(
            {"b.com", "y.com", "b.co", "bb.cc", "gg.hh", "b..com", "-b.com", "b.cd.ef-gh.ij"}
        ),
    ),
    "docs/superpowers/plans/2026-10-24-hivewise-m2a-harvest-loop.md": (
        "the M2a plan quoting the remote and redaction cases",
        frozenset({"alice@" + "github.com", "db." + "internal"}),
    ),
}
# Domains real people have mail at: never exempted as a bare domain.
REAL_DOMAINS = frozenset({"github.com", "anthropic.com"})

_PIN = re.compile(r"# private-list: (\d+) entries, hmac-sha256 ([0-9a-f]{64})")
_PIN_START = "# private-list:"
_SHAPES = ("name", "address", "host", "home")
_HISTORY_PLACES = ("patch", "patch-path", "message", "tag-message", "identity")
_HISTORY_KINDS = frozenset(
    {f"{shape}:{place}" for shape in _SHAPES for place in _HISTORY_PLACES} | {"merge-line"}
)
_PATTERN_CHARACTERS = frozenset("*?[")
_REASON_LENGTH = 10


@dataclass(frozen=True)
class Hit:
    kind: str  # one of the kinds in the module's table
    location: str  # never the matched value
    # never the value: a name: kind's matched list entry, by its place (from 1); an address:,
    # host: or home: kind's match, by its place among every raw match of that kind at that
    # location, before any clearing (from 1); 0 for every other kind
    entry: int = 0


@dataclass(frozen=True)
class Accepted:  # release/public-history.txt, parsed
    pin: tuple[int, str] | None  # (n, hex digest) of the `# private-list:` line
    hits: frozenset[tuple[str, str, int]]  # {(kind, location, entry)}


def home_owners(text: str) -> frozenset[str]:
    """Each home owner in `text` that no SYNTHETIC_HOMES name is, casefolded."""
    owners = {
        match.group(1).casefold()
        for pattern in (HOME_PATH, HOME_DASHED)
        for match in pattern.finditer(text)
    }
    return frozenset(owner for owner in owners if owner not in SYNTHETIC_HOMES)


def names_a_home(text: str) -> bool:
    return bool(home_owners(text))


def _fixture_set(path: str | None) -> frozenset[str]:
    if path is None:
        return frozenset()
    fixture = ADDRESS_FIXTURES.get(path)
    return fixture[1] if fixture else frozenset()


def synthetic_address(address: str, path: str | None) -> bool:
    """True for an address allowed anywhere, on an example domain or under an example suffix,
    a GitHub bot's, or one its file's ADDRESS_FIXTURES set holds (whole, or by its domain
    when that domain is not one real people have mail at)."""
    address = address.lower()
    domain = address.rpartition("@")[2]
    if address in ALLOWED_ADDRESSES:
        return True
    if domain in EXAMPLE_DOMAINS or domain.endswith(EXAMPLE_SUFFIXES):
        return True
    if address.endswith("[bot]@users.noreply.github.com"):
        return True
    held = _fixture_set(path)
    return address in held or (domain in held and domain not in REAL_DOMAINS)


def synthetic_host(host: str, path: str | None) -> bool:
    """True for a host under an example suffix, or one its file's ADDRESS_FIXTURES set holds."""
    host = host.lower()
    return host.endswith(EXAMPLE_SUFFIXES) or host in _fixture_set(path)


def _lines(text: str) -> list[str]:
    """The lines of `text`, split at line feeds only, without the empty one a final feed ends."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _read_list_file(root: Path, name: str) -> list[str] | None:
    path = root / name
    if not path.is_file():
        return None
    return _lines(path.read_bytes().decode("utf-8", errors="replace"))


def _entry_line(line: str) -> bool:
    return bool(line) and not line.startswith("#")


def _by_design_shape(columns: list[str]) -> bool:
    """An entry's form alone, as `public_by_design` reads it: three columns, one plain path that
    is not the list itself, and a reason."""
    if len(columns) != 3:
        return False
    path, _line, reason = columns
    return (
        bool(path)
        and not _PATTERN_CHARACTERS & set(path)
        and path != PUBLIC_BY_DESIGN
        and len(reason) >= _REASON_LENGTH
    )


def public_by_design(root: Path) -> dict[str, frozenset[str]]:
    """{path: {its one exempt line}} from PUBLIC_BY_DESIGN; {} when the file is absent. A
    malformed entry, and every entry after a path's first, exempts nothing."""
    lines = _read_list_file(root, PUBLIC_BY_DESIGN)
    entries: dict[str, frozenset[str]] = {}
    seen: set[str] = set()
    for line in lines or ():
        if not _entry_line(line):
            continue
        columns = line.split("\t")
        if _by_design_shape(columns) and columns[0] not in seen:
            entries[columns[0]] = frozenset({columns[1]})
        seen.add(columns[0])
    return entries


@dataclass(frozen=True)
class _HistoryLine:
    number: int
    columns: tuple[str, ...]
    hit: tuple[str, str, int] | None  # None when the entry is malformed


def _history_lines(root: Path) -> tuple[tuple[int, str] | None, list[_HistoryLine], list[int]]:
    """PUBLIC_HISTORY read: its pin, each entry line, and the line numbers of malformed pin
    lines (a second pin, a pin below an entry, or a `# private-list:` line of another form)."""
    lines = _read_list_file(root, PUBLIC_HISTORY) or []
    pin: tuple[int, str] | None = None
    entries: list[_HistoryLine] = []
    bad_pins: list[int] = []
    seen: set[tuple[str, str, int]] = set()
    for number, line in enumerate(lines, 1):
        if line.startswith(_PIN_START):
            found = _PIN.fullmatch(line)
            if found is None or pin is not None or entries:
                bad_pins.append(number)
            else:
                pin = (int(found.group(1)), found.group(2))
            continue
        if not _entry_line(line):
            continue
        columns = tuple(line.split("\t"))
        hit = _history_hit(columns, pin is not None)
        if hit is not None and hit in seen:
            hit = None
        if hit is not None:
            seen.add(hit)
        entries.append(_HistoryLine(number, columns, hit))
    return pin, entries, bad_pins


def _history_hit(columns: tuple[str, ...], pinned: bool) -> tuple[str, str, int] | None:
    if len(columns) != 4:
        return None
    kind, location, entry, reason = columns
    if kind not in _HISTORY_KINDS or not location or len(reason) < _REASON_LENGTH:
        return None
    if not (entry.isascii() and entry.isdigit()) or entry != str(int(entry)):
        return None
    number = int(entry)
    if (kind == "merge-line") != (number == 0):
        return None
    if kind.startswith("name:") and not pinned:
        return None
    return kind, location, number


def public_history(root: Path) -> Accepted:
    """PUBLIC_HISTORY parsed; Accepted(None, frozenset()) when the file is absent. A malformed
    entry is in neither field."""
    pin, entries, _bad = _history_lines(root)
    return Accepted(pin, frozenset(line.hit for line in entries if line.hit is not None))


def entry_problems(root: Path) -> list[Hit]:
    """A `list` hit for each line of PUBLIC_BY_DESIGN or PUBLIC_HISTORY whose form is wrong.

    PUBLIC_BY_DESIGN: an entry is three tab-separated columns: one file `git ls-files` lists
    (no directory, no pattern, never the list itself), one whole line that file holds on disk,
    and a reason of at least 10 characters; one entry per path. PUBLIC_HISTORY: an entry is
    four columns (a history kind, a location, an entry number, a reason), each once, a `name:`
    entry below the one well-formed pin line, which stands above every entry."""
    problems: list[Hit] = []
    lines = _read_list_file(root, PUBLIC_BY_DESIGN)
    if lines is not None:
        tracked = set(_split_nul(_git(root, "ls-files", "-z")))
        held: dict[str, set[str] | None] = {}
        seen: set[str] = set()
        for number, line in enumerate(lines, 1):
            if not _entry_line(line):
                continue
            columns = line.split("\t")
            path = columns[0]
            good = (
                _by_design_shape(columns)
                and path in tracked
                and path not in seen
                and columns[1] in _held_lines(root, path, held)
            )
            seen.add(path)
            if not good:
                problems.append(Hit("list", f"{PUBLIC_BY_DESIGN}:{number}"))
    _pin, entries, bad_pins = _history_lines(root)
    numbers = sorted(bad_pins + [line.number for line in entries if line.hit is None])
    problems.extend(Hit("list", f"{PUBLIC_HISTORY}:{number}") for number in numbers)
    return problems


def _held_lines(root: Path, path: str, cache: dict[str, set[str] | None]) -> set[str]:
    if path not in cache:
        try:
            cache[path] = set(_lines((root / path).read_bytes().decode("utf-8")))
        except (OSError, UnicodeDecodeError):
            cache[path] = None
    return cache[path] or set()


# Variables that would point a command at another repository, index or diff program.
_GIT_REDIRECTS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
)
# Read-only diff flags: no colour, no external diff, no text conversion, no rename pairing.
_DIFF_FLAGS = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames")


class GitError(Exception):
    """A git command failed; its message is fixed, never an argument."""


class PrivateListError(Exception):
    """A list or key that cannot be used; its message is one fixed reason, never a value."""


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_REDIRECTS}
    env.update(extra or {})
    return env


def _run(
    repo: Path,
    args: Sequence[str | bytes],
    data: bytes | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """One git command in `repo`, its output captured. Its stdin is DEVNULL, or `data` for the
    one command that reads its input there (`cat-file --batch`), never the terminal."""
    command: list[str | bytes] = ["git", *args]
    if data is None:
        return subprocess.run(
            command,
            cwd=repo,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=env if env is not None else _git_env(),
        )
    return subprocess.run(
        command,
        cwd=repo,
        capture_output=True,
        input=data,
        env=env if env is not None else _git_env(),
    )


def _git(
    repo: Path,
    *args: str | bytes,
    data: bytes | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> bytes:
    done = _run(repo, args, data, env)
    if check and done.returncode != 0:
        raise GitError("a git command failed")
    return done.stdout


def _split_nul(raw: bytes) -> list[str]:
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part]


def _text_of(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


# --- the lists ---------------------------------------------------------------------------


def _inside(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _repository_places(repo: Path) -> list[Path]:
    """`repo`, every worktree `git worktree list` prints for it, and its common git directory."""
    places = [repo.resolve()]
    listed = _run(repo, ("worktree", "list", "--porcelain", "-z"))
    if listed.returncode == 0:
        for field_ in listed.stdout.split(b"\0"):
            if field_.startswith(b"worktree "):
                places.append(Path(os.fsdecode(field_[len(b"worktree ") :])).resolve())
    common = _run(repo, ("rev-parse", "--git-common-dir"))
    if common.returncode == 0 and common.stdout.strip():
        places.append((repo / os.fsdecode(common.stdout.strip())).resolve())
    return places


def _list_bytes(repo: Path, env: str, places: Sequence[Path] | None = None) -> bytes:
    named = os.environ.get(env)
    if not named:
        raise PrivateListError(f"{env} is not set")
    path = Path(named).resolve()
    if not path.is_file():
        raise PrivateListError(f"{env} names no file")
    if places is None:
        places = _repository_places(repo)
    if any(_inside(path, place) for place in places):
        raise PrivateListError(f"{env} names a file inside the repository")
    return path.read_bytes()


def private_list(repo: Path, env: str = PRIVATE_LIST_ENV) -> tuple[str, ...]:
    """The entries of the list the variable `env` names, casefolded, in their order. The file
    lies outside `repo`, its worktrees and its git directory; it is UTF-8 with no byte-order
    mark, no carriage return and no blank line; each entry has no whitespace at either end and
    at least 3 characters."""
    return _entries(repo, env, None)


def _entries(repo: Path, env: str, places: Sequence[Path] | None) -> tuple[str, ...]:
    raw = _list_bytes(repo, env, places)
    if raw.startswith(b"\xef\xbb\xbf"):
        raise PrivateListError(f"{env} names a file that starts with a byte-order mark")
    if b"\r" in raw:
        raise PrivateListError(f"{env} names a file that holds a carriage return")
    try:
        entries = _lines(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise PrivateListError(f"{env} names a file that is not UTF-8") from None
    if not entries:
        raise PrivateListError(f"{env} names an empty file")
    for entry in entries:
        if not entry.strip():
            raise PrivateListError(f"{env} names a file that holds a blank line")
        if entry != entry.strip():
            raise PrivateListError(f"{env} names an entry with whitespace at an end")
        if len(entry) < 3:
            raise PrivateListError(f"{env} names an entry under 3 characters")
    return tuple(entry.casefold() for entry in entries)


def list_key(repo: Path) -> bytes:
    """The bytes of the file LIST_KEY_ENV names, without a final newline: at least 32."""
    raw = _list_bytes(repo, LIST_KEY_ENV)
    key = raw[:-1] if raw.endswith(b"\n") else raw
    if len(key) < 32:
        raise PrivateListError(f"{LIST_KEY_ENV} names a key under 32 bytes")
    return key


def list_digest(entries: Sequence[str], key: bytes) -> str:
    return hmac.new(key, "\n".join(entries).encode(), "sha256").hexdigest()


@dataclass(frozen=True)
class _Lists:
    private: tuple[str, ...]
    tree: tuple[str, ...] = ()
    public: tuple[str, ...] = ()

    @property
    def every_entry(self) -> tuple[str, ...]:
        return self.private + self.tree + self.public

    @property
    def own_addresses(self) -> frozenset[str]:
        return frozenset(entry for entry in self.public if "@" in entry)

    @property
    def own_logins(self) -> frozenset[str]:
        return frozenset(entry for entry in self.public if "@" not in entry)

    @property
    def machine_hosts(self) -> frozenset[str]:
        return frozenset(self.tree) | frozenset(f"{entry}.lan" for entry in self.tree)


def _load_lists(repo: Path, places: Sequence[Path] | None = None) -> _Lists:
    """The three lists, each outside `places`: by default `repo`, its worktrees and its git
    directory."""
    places = _repository_places(repo) if places is None else places
    return _Lists(
        _entries(repo, PRIVATE_LIST_ENV, places),
        _entries(repo, TREE_LIST_ENV, places),
        _entries(repo, PUBLIC_LIST_ENV, places),
    )


def _verify_pin(repo: Path, private: tuple[str, ...]) -> None:
    """When an accepted entry names a private-list entry, the list still begins with the
    entries its pin was taken over."""
    pin, entries, _bad = _history_lines(repo)
    if not any(line.columns[0].startswith("name:") for line in entries):
        return
    if pin is None:
        raise PrivateListError("the accepted history names a list entry without a pin")
    count, digest = pin
    if len(private) < count:
        raise PrivateListError("the private list is shorter than its pin")
    if not hmac.compare_digest(list_digest(private[:count], list_key(repo)), digest):
        raise PrivateListError("the private list's pinned entries changed")


# --- the shapes --------------------------------------------------------------------------


def _distinct(values: Iterable[str]) -> list[str]:
    """`values` casefolded, each once, in order of first appearance."""
    return list(dict.fromkeys(value.casefold() for value in values))


def _home_captures(text: str) -> list[str]:
    found = sorted(
        (match.start(1), match.group(1))
        for pattern in (HOME_PATH, HOME_DASHED)
        for match in pattern.finditer(text)
    )
    return _distinct(owner for _start, owner in found)


def _named(text: str, entries: Sequence[str]) -> list[int]:
    folded = text.casefold()
    return [place for place, entry in enumerate(entries, 1) if entry in folded]


def _homes(
    text: str, place: str, location: str, logins: frozenset[str], public: Counter[str]
) -> list[Hit]:
    owners = home_owners(text)
    hits: list[Hit] = []
    for number, owner in enumerate(_home_captures(text), 1):
        if owner not in owners:
            continue
        if owner in logins:
            public["home"] += 1
        else:
            hits.append(Hit(f"home:{place}", location, number))
    return hits


def _shapes(
    text: str, place: str, location: str, path: str | None, lists: _Lists, public: Counter[str]
) -> list[Hit]:
    """The private list's entries and every shape `text` holds, as the history is read: the
    user's own addresses and logins, and this machine's names as hosts, subtracted and counted
    in `public`."""
    hits = [Hit(f"name:{place}", location, number) for number in _named(text, lists.private)]
    hits += _homes(text, place, location, lists.own_logins, public)
    for number, address in enumerate(_distinct(m.group(0) for m in EMAIL.finditer(text)), 1):
        if synthetic_address(address, path):
            continue
        if address in lists.own_addresses:
            public["address"] += 1
        else:
            hits.append(Hit(f"address:{place}", location, number))
    for number, host in enumerate(_distinct(m.group(0) for m in INTERNAL_HOST.finditer(text)), 1):
        if synthetic_host(host, path):
            continue
        if host in lists.machine_hosts:
            public["host"] += 1
        else:
            hits.append(Hit(f"host:{place}", location, number))
    return hits


def _tree_shapes(text: str, place: str, location: str, lists: _Lists) -> list[Hit]:
    """The private and the tree list's entries, and every home, as the tree is read."""
    entries = lists.private + lists.tree
    hits = [Hit(f"name:{place}", location, number) for number in _named(text, entries)]
    return hits + _homes(text, place, location, frozenset(), Counter())


def _holds_something(text: str, lists: _Lists) -> bool:
    """True when `text`, a path, holds a list entry, a home, an address or an internal host:
    such a path is written by its place, never by itself."""
    folded = text.casefold()
    return (
        any(entry in folded for entry in lists.every_entry)
        or names_a_home(text)
        or EMAIL.search(text) is not None
        or INTERNAL_HOST.search(text) is not None
    )


def _read_columns(line: str) -> str:
    """A line of PUBLIC_BY_DESIGN as the checks read it: a comment or a malformed line whole,
    an entry's path and reason columns only."""
    columns = line.split("\t")
    if line.startswith("#") or len(columns) != 3:
        return line
    return f"{columns[0]}\t{columns[2]}"


# --- reading the repository ----------------------------------------------------------------


@dataclass
class _Result:
    hits: list[Hit] = field(default_factory=list)
    public: Counter[str] = field(default_factory=Counter)
    commits: int = 0
    tags: int = 0
    files: int = 0


@dataclass(frozen=True)
class _Object:
    headers: tuple[tuple[str, str], ...]  # (name, value), continuation lines folded in
    message: str


def _parse_object(raw: bytes | None) -> _Object:
    head, _blank, message = _text_of(raw or b"").partition("\n\n")
    headers: list[tuple[str, str]] = []
    for line in head.split("\n"):
        if line.startswith(" ") and headers:
            name, value = headers[-1]
            headers[-1] = (name, f"{value}\n{line[1:]}")
        elif line:
            name, _space, value = line.partition(" ")
            headers.append((name, value))
    return _Object(tuple(headers), message)


_IDENT = re.compile(r"(.*?) ?<([^<>]*)>(?: .*)?", re.DOTALL)


def _identity_fields(found: _Object, roles: Sequence[str]) -> list[tuple[str, str]]:
    """[(`<role>-name`, name), (`<role>-email`, email)] for each role's first header."""
    fields: list[tuple[str, str]] = []
    for role in roles:
        value = next((v for name, v in found.headers if name == role), None)
        if value is None:
            continue
        parts = _IDENT.fullmatch(value)
        name, email = (parts.group(1), parts.group(2)) if parts else (value, "")
        fields += [(f"{role}-name", name), (f"{role}-email", email)]
    return fields


def _contents(repo: Path, names: Sequence[str]) -> list[bytes | None]:
    """Each object's content from one `cat-file --batch`; None for a missing one."""
    if not names:
        return []
    out = _git(repo, "cat-file", "--batch", data="".join(f"{name}\n" for name in names).encode())
    found: list[bytes | None] = []
    at = 0
    for _name in names:
        end = out.index(b"\n", at)
        header = out[at:end].split(b" ")
        at = end + 1
        if len(header) != 3 or not header[2].isdigit():
            found.append(None)
            continue
        size = int(header[2])
        found.append(out[at : at + size])
        at += size + 1
    return found


def _tree_entries(repo: Path, rev: str) -> list[tuple[str, str, bytes]]:
    """[(type, object id, path)] of `ls-tree -r -z --full-tree <rev>`, in its order."""
    entries: list[tuple[str, str, bytes]] = []
    for record in _git(repo, "ls-tree", "-r", "-z", "--full-tree", rev).split(b"\0"):
        if not record:
            continue
        meta, _tab, path = record.partition(b"\t")
        _mode, kind, oid = meta.decode().split(" ")
        entries.append((kind, oid, path))
    return entries


def _changed_paths(repo: Path, base: str, sha: str) -> list[bytes]:
    out = _git(repo, "diff-tree", "-r", "-z", *_DIFF_FLAGS, "--name-only", base, sha)
    return [path for path in out.split(b"\0") if path]


_HUNK = re.compile(rb"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _added_lines(repo: Path, base: str, sha: str, path: bytes) -> list[tuple[int, bytes]]:
    """[(line in the new file, its bytes)] for each line the commit adds at `path`: the `+`
    lines after each `@@` header, never the `+++` header."""
    out = _git(
        repo,
        "--literal-pathspecs",
        "diff-tree",
        "-p",
        "-a",
        "-U0",
        *_DIFF_FLAGS,
        base,
        sha,
        "--",
        path,
    )
    added: list[tuple[int, bytes]] = []
    number: int | None = None
    for line in out.split(b"\n"):
        if line.startswith(b"@@"):
            hunk = _HUNK.match(line)
            number = int(hunk.group(1)) if hunk else None
        elif number is not None and line.startswith(b"+"):
            added.append((number, line[1:]))
            number += 1
    return added


def _empty_tree(sha: str) -> str:
    """The empty tree's id in the object format `sha`, a commit id, is written in."""
    return hashlib.new("sha1" if len(sha) == 40 else "sha256", b"tree 0\0").hexdigest()


@dataclass(frozen=True)
class _Scope:
    commits: tuple[str, ...]
    tags: tuple[str, ...]  # annotated tag objects
    refs: tuple[str, ...]  # every ref name, with since=None only


def _refs(repo: Path) -> list[tuple[str, str, str, str]]:
    """[(ref name, object id, object type, the id a tag points at)] for every ref, in
    `for-each-ref` order. A ref name holds no space and no line feed."""
    out = _git(
        repo, "for-each-ref", "--format=%(objectname) %(objecttype) %(*objectname) %(refname)"
    )
    refs: list[tuple[str, str, str, str]] = []
    for line in _text_of(out).splitlines():
        oid, kind, target, name = line.split(" ", 3)
        refs.append((name, oid, kind, target))
    return refs


def _annotated(refs: Sequence[tuple[str, str, str, str]], within: set[str] | None) -> list[str]:
    tags = [
        oid
        for name, oid, kind, target in refs
        if name.startswith("refs/tags/") and kind == "tag" and (within is None or target in within)
    ]
    return list(dict.fromkeys(tags))


def _scope(repo: Path, since: str | None) -> _Scope:
    """With since=None: every commit `rev-list --all` reaches, every annotated tag, every ref.
    With a REV: the commits of REV..HEAD, and the annotated tags on one of them; a REV that is
    not an ancestor of HEAD raises ValueError."""
    if since is None:
        commits = _git(repo, "rev-list", "--all").decode().split()
        refs = _refs(repo)
        return _Scope(tuple(commits), tuple(_annotated(refs, None)), tuple(r[0] for r in refs))
    if not since or since.startswith("-"):
        raise ValueError("since is not a commit")
    resolved = _run(repo, ("rev-parse", "--verify", "--quiet", f"{since}^{{commit}}"))
    sha = resolved.stdout.decode().strip()
    if resolved.returncode != 0 or not sha:
        raise ValueError("since is not a commit")
    if _run(repo, ("merge-base", "--is-ancestor", sha, "HEAD")).returncode != 0:
        raise ValueError("since is not an ancestor of HEAD")
    commits = _git(repo, "rev-list", f"{sha}..HEAD").decode().split()
    return _Scope(tuple(commits), tuple(_annotated(_refs(repo), set(commits))), ())


# --- the checks --------------------------------------------------------------------------


def _tree(root: Path, lists: _Lists) -> _Result:
    result = _Result()
    kept = public_by_design(root)
    entries = _tree_entries(root, "HEAD")
    contents = iter(_contents(root, [oid for kind, oid, _path in entries if kind == "blob"]))
    for place, (kind, _oid, raw_path) in enumerate(entries, 1):
        path = _text_of(raw_path)
        result.hits += _tree_shapes(path, "tree-path", f"#{place}", lists)
        if kind != "blob":
            continue
        result.files += 1
        shown = f"#{place}" if _holds_something(path, lists) else path
        own = kept.get(path, frozenset())
        for number, line in enumerate(_lines(_text_of(next(contents) or b"")), 1):
            if line in own:
                continue
            text = _read_columns(line) if path == PUBLIC_BY_DESIGN else line
            result.hits += _tree_shapes(text, "tree-line", f"{shown}:{number}", lists)
    result.hits += entry_problems(root)
    dirty = _git(root, "diff", "--name-only", "-z", *_DIFF_FLAGS, "HEAD")
    for place, raw_path in enumerate((p for p in dirty.split(b"\0") if p), 1):
        path = _text_of(raw_path)
        result.hits.append(Hit("dirty", f"#{place}" if _holds_something(path, lists) else path))
    return result


def check_tree(root: Path) -> list[Hit]:
    """HEAD's paths and blobs against the private and the tree list and for a home, minus each
    file's public_by_design lines; every entry_problems hit; and each tracked file that
    differs from HEAD."""
    return _tree(root, _load_lists(root)).hits


def _subtract(result: _Result, repo: Path, since: str | None, merge_lines: bool) -> None:
    """Drops each hit PUBLIC_HISTORY accepts. With since=None, adds a `list` hit for each of its
    entries (its `merge-line` ones, or all the others) that is malformed, names a private-list
    entry beyond the pin, or names no hit this run found."""
    pin, entries, _bad = _history_lines(repo)
    pinned = pin[0] if pin else 0
    found = {(hit.kind, hit.location, hit.entry) for hit in result.hits}
    accepted = {
        hit
        for hit in public_history(repo).hits
        if not (hit[0].startswith("name:") and hit[2] > pinned)
    }
    result.hits = [h for h in result.hits if (h.kind, h.location, h.entry) not in accepted]
    if since is not None:
        return
    for line in entries:
        if (line.columns[0] == "merge-line") != merge_lines:
            continue
        if line.hit is None or line.hit not in accepted or line.hit not in found:
            result.hits.append(Hit("list", f"{PUBLIC_HISTORY}:{line.number}"))


def _history(repo: Path, since: str | None, lists: _Lists) -> _Result:
    _verify_pin(repo, lists.private)
    scope = _scope(repo, since)
    result = _Result(commits=len(scope.commits), tags=len(scope.tags))
    kept = public_by_design(repo)
    trees: dict[str, dict[bytes, tuple[str, str]]] = {}
    for sha, raw in zip(scope.commits, _contents(repo, scope.commits), strict=True):
        commit = _parse_object(raw)
        for name, value in _identity_fields(commit, ("author", "committer")):
            result.hits += _shapes(value, "identity", f"{sha} {name}", None, lists, result.public)
        for number, line in enumerate(_lines(commit.message), 1):
            location = f"{sha} message:{number}"
            result.hits += _shapes(line, "message", location, None, lists, result.public)
        parents = [value for name, value in commit.headers if name == "parent"]
        base = parents[0] if parents else _empty_tree(sha)
        others = [_paths_of(repo, parent, trees) for parent in parents[1:]]
        for place, raw_path in enumerate(_changed_paths(repo, base, sha), 1):
            result.hits += _patch(repo, sha, base, place, raw_path, others, kept, lists, result)
    for oid, raw in zip(scope.tags, _contents(repo, scope.tags), strict=True):
        found = _parse_object(raw)
        for name, value in _identity_fields(found, ("tagger",)):
            result.hits += _shapes(value, "identity", f"{oid} {name}", None, lists, result.public)
        for number, line in enumerate(_lines(found.message), 1):
            location = f"{oid} message:{number}"
            result.hits += _shapes(line, "tag-message", location, None, lists, result.public)
    for place, ref in enumerate(scope.refs, 1):
        result.hits += _shapes(ref, "ref", f"ref#{place}", None, lists, result.public)
    _subtract(result, repo, since, merge_lines=False)
    return result


def _paths_of(
    repo: Path, rev: str, cache: dict[str, dict[bytes, tuple[str, str]]]
) -> dict[bytes, tuple[str, str]]:
    if rev not in cache:
        cache[rev] = {path: (kind, oid) for kind, oid, path in _tree_entries(repo, rev)}
    return cache[rev]


def _patch(
    repo: Path,
    sha: str,
    base: str,
    place: int,
    raw_path: bytes,
    others: list[dict[bytes, tuple[str, str]]],
    kept: dict[str, frozenset[str]],
    lists: _Lists,
    result: _Result,
) -> list[Hit]:
    """One path of one commit: the path itself (`patch-path`) and each line it adds (`patch`).
    For a merge, a path another parent holds, and a line another parent's blob at that path
    holds, were read at the commit that added them and are skipped here."""
    path = _text_of(raw_path)
    held = [other[raw_path] for other in others if raw_path in other]
    hits: list[Hit] = []
    if not held:
        location = f"{sha} path#{place}"
        hits += _shapes(path, "patch-path", location, None, lists, result.public)
    elsewhere: set[bytes] = set()
    for content in _contents(repo, [oid for kind, oid in held if kind == "blob"]):
        elsewhere.update((content or b"").split(b"\n"))
    shown = f"path#{place}" if _holds_something(path, lists) else path
    own = kept.get(path, frozenset())
    for number, raw_line in _added_lines(repo, base, sha, raw_path):
        line = _text_of(raw_line)
        if raw_line in elsewhere or line in own:
            continue
        text = _read_columns(line) if path == PUBLIC_BY_DESIGN else line
        hits += _shapes(text, "patch", f"{sha} {shown}:{number}", path, lists, result.public)
    return hits


def check_history(repo: Path, since: str | None) -> list[Hit]:
    """Each commit's message, identity, paths and added lines, each annotated tag's tagger and
    message, and (since=None) each ref name, against the private list and for every shape,
    minus PUBLIC_HISTORY's accepted hits."""
    return _history(repo, since, _load_lists(repo)).hits


_COMMIT_HEADERS = frozenset({"tree", "parent", "author", "committer"})
_TAG_HEADERS = frozenset({"object", "type", "tag", "tagger"})


def _identities(repo: Path, since: str | None, public_name: str, public_email: str) -> _Result:
    scope = _scope(repo, since)
    result = _Result(commits=len(scope.commits), tags=len(scope.tags))
    groups = (
        (scope.commits, ("author", "committer"), _COMMIT_HEADERS),
        (scope.tags, ("tagger",), _TAG_HEADERS),
    )
    for names, roles, allowed in groups:
        for oid, raw in zip(names, _contents(repo, names), strict=True):
            found = _parse_object(raw)
            for name, value in _identity_fields(found, roles):
                expected = public_name if name.endswith("-name") else public_email
                if value != expected:
                    result.hits.append(Hit("not-public", f"{oid} {name}"))
            for place, (header, _value) in enumerate(found.headers, 1):
                if header not in allowed:
                    result.hits.append(Hit("header", f"{oid} header#{place}"))
    return result


def check_identities(
    repo: Path, since: str | None, public_name: str, public_email: str
) -> list[Hit]:
    """Each commit's author and committer, and each tag's tagger, is exactly the public
    identity, and each object holds only the headers an unsigned one holds."""
    return _identities(repo, since, public_name, public_email).hits


def _merge_lines(patch: bytes, parents: int) -> list[int]:
    """The result's line number of each non-blank line a combined diff adds against every
    parent."""
    marker = b"@" * (parents + 1)
    hunk = re.compile(rb"\+(\d+)(?:,\d+)? " + re.escape(marker))
    numbers: list[int] = []
    number: int | None = None
    for line in patch.split(b"\n"):
        if line.startswith(marker + b" "):
            start = hunk.search(line)
            number = int(start.group(1)) if start else None
            continue
        prefix = line[:parents]
        if number is None or len(prefix) < parents or not set(prefix) <= set(b" +-"):
            continue
        if b"-" in prefix:
            continue  # a line the result does not hold
        if prefix == b"+" * parents and line[parents:].strip():
            numbers.append(number)
        number += 1
    return numbers


def _merges(repo: Path, since: str | None, lists: _Lists) -> _Result:
    _verify_pin(repo, lists.private)
    scope = _scope(repo, since)
    result = _Result(commits=len(scope.commits), tags=len(scope.tags))
    for sha, raw in zip(scope.commits, _contents(repo, scope.commits), strict=True):
        parents = [value for name, value in _parse_object(raw).headers if name == "parent"]
        if len(parents) < 2:
            continue
        for place, raw_path in enumerate(_changed_paths(repo, parents[0], sha), 1):
            path = _text_of(raw_path)
            shown = f"path#{place}" if _holds_something(path, lists) else path
            patch = _git(
                repo,
                "--literal-pathspecs",
                "diff-tree",
                "--cc",
                "-p",
                "-a",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                sha,
                "--",
                raw_path,
            )
            for number in _merge_lines(patch, len(parents)):
                result.hits.append(Hit("merge-line", f"{sha} {shown}:{number}"))
    _subtract(result, repo, since, merge_lines=True)
    return result


def check_merges(repo: Path, since: str | None) -> list[Hit]:
    """Each non-blank line a merge's resolution adds that neither parent holds: the lines a
    secret scan of each commit's own diff never reads."""
    return _merges(repo, since, _load_lists(repo)).hits


def _files(root: Path, lists: _Lists) -> _Result:
    names: list[str] = []
    for directory, _dirs, files in os.walk(root):
        for name in files:
            path = Path(directory) / name
            if path.is_file() and not path.is_symlink():
                names.append(path.relative_to(root).as_posix())
    names.sort()
    result = _Result(files=len(names))
    for place, name in enumerate(names, 1):
        shown = f"#{place}" if _holds_something(name, lists) else name
        for number, line in enumerate(_lines(_text_of((root / name).read_bytes())), 1):
            result.hits += _shapes(line, "file", f"{shown}:{number}", None, lists, result.public)
    return result


def check_files(root: Path) -> list[Hit]:
    """Every regular file under `root`, a directory of dumped text, read as a message is. It
    runs no git: each list lies outside `root`."""
    return _files(root, _load_lists(root, [root.resolve()])).hits


def identity_kinds(repo: Path) -> dict[str, int]:
    """The distinct author, committer and tagger emails of all history, counted by kind."""
    scope = _scope(repo, None)
    emails: set[str] = set()
    for names, roles in ((scope.commits, ("author", "committer")), (scope.tags, ("tagger",))):
        for raw in _contents(repo, names):
            for name, value in _identity_fields(_parse_object(raw), roles):
                if name.endswith("-email"):
                    emails.add(value.casefold())
    counts = {"noreply": 0, "bot": 0, "other": 0}
    for email in emails:
        if "[bot]@" in email or email == "noreply@github.com":
            counts["bot"] += 1
        elif email.endswith("@users.noreply.github.com"):
            counts["noreply"] += 1
        else:
            counts["other"] += 1
    return counts


# --- the control -------------------------------------------------------------------------


def control(private: Sequence[str], tree: Sequence[str]) -> list[str]:
    """Plants `private[0]`, a home, an address and a host in every place the checks read, in a
    throwaway repository under the machine's own config with its hooks off, runs the code the
    checks run, and returns each kind it expected and did not get, `merge` when the merge it
    plants (`--no-ff`, so a `merge.ff=only` in the machine's config cannot turn it away) is
    not a merge, and `tree-list-in-history` when the history reported `tree[0]`."""
    secret, machine = private[0], tree[0]
    home = "/Users/" + "ctl" + "owner" + "/x"
    address = "ctl.person" + "@" + "control-mail" + ".io"
    host = "ctl" + "build." + "corp"
    planted = f"{secret} {home}"
    plain = ("Control", "control" + "@" + "example.test")
    with tempfile.TemporaryDirectory() as scratch:
        hooks = Path(scratch) / "hooks"
        work = Path(scratch) / "work"
        hooks.mkdir()
        work.mkdir()
        flags = (
            "-c",
            f"core.hooksPath={hooks}",
            "-c",
            "commit.gpgSign=false",
            "-c",
            "tag.gpgSign=false",
        )

        def run(*args: str, who: tuple[str, str] = plain, check: bool = True) -> str:
            identity = {
                "GIT_AUTHOR_NAME": who[0],
                "GIT_AUTHOR_EMAIL": who[1],
                "GIT_COMMITTER_NAME": who[0],
                "GIT_COMMITTER_EMAIL": who[1],
            }
            out = _git(work, *flags, *args, env=_git_env(identity), check=check)
            return _text_of(out).strip()

        def commit(files: dict[str, str], message: str, who: tuple[str, str] = plain) -> None:
            for name, text in files.items():
                (work / name).write_text(text, encoding="utf-8")
            run("add", "-A")
            # not -q: the capture alone keeps its summary line, which names the subject, off
            # the terminal, and a test proves it does
            run("commit", "-m", message, who=who)

        run("init", "-q")
        commit(
            {"c.md": "base\n", "p.md": f"{planted}\n{address} {host}\n"},
            f"{planted}\n\n{address} {host}\n",
            who=(planted, plain[1]),
        )
        commit({"m.md": f"{machine}\n"}, machine)
        run("checkout", "-q", "-b", "control-side")
        commit({"c.md": "side\n"}, "side")
        run("checkout", "-q", "-")
        commit({"c.md": "home\n"}, "home")
        # --no-ff: a merge.ff=only in the machine's config would otherwise refuse it, and the
        # commit below would then be no merge (its conflict is what keeps it from fast-forwarding)
        run("merge", "-q", "--no-ff", "--no-edit", "control-side", check=False)
        commit({"c.md": f"{planted}\n"}, "merge")
        planted_merge = bool(run("rev-parse", "--verify", "-q", "HEAD^2", check=False))
        run("tag", "-a", "control", "-m", planted, who=(planted, plain[1]))
        # the merge, the planted commit and the machine's (its first parent's line), the tag
        ids = run("rev-parse", "HEAD", "HEAD~3", "HEAD~2", "refs/tags/control").split()
        merged, first, machine_commit, tagged = ids
        lists = _Lists(tuple(private), tuple(tree))
        in_tree = _tree(work, lists).hits
        history = _history(work, None, lists).hits
    expected: list[tuple[str, list[Hit], str, int | None]] = [
        ("name:tree-line", in_tree, "", 1),
        ("home:tree-line", in_tree, "", None),
        ("name:tree-line", in_tree, "", len(private) + 1),
    ]
    for shape in ("name", "home"):
        expected += [
            (f"{shape}:patch", history, f"{first} ", None),
            (f"{shape}:message", history, f"{first} message:1", None),
            (f"{shape}:identity", history, f"{first} author-name", None),
            (f"{shape}:identity", history, f"{first} committer-name", None),
            (f"{shape}:patch", history, f"{merged} ", None),
            (f"{shape}:identity", history, f"{tagged} tagger-name", None),
            (f"{shape}:tag-message", history, f"{tagged} message:1", None),
        ]
    for shape in ("address", "host"):
        expected += [
            (f"{shape}:patch", history, f"{first} ", None),
            (f"{shape}:message", history, f"{first} message:3", None),
        ]
    missed = [
        kind
        for kind, pool, prefix, entry in expected
        if not any(
            hit.kind == kind
            and hit.location.startswith(prefix)
            and (entry is None or hit.entry == entry)
            for hit in pool
        )
    ]
    if not planted_merge:
        missed.append("merge")
    if any(
        hit.kind.startswith("name:") and hit.location.startswith(f"{machine_commit} ")
        for hit in history
    ):
        missed.append("tree-list-in-history")
    return list(dict.fromkeys(missed))


# --- the command -------------------------------------------------------------------------

_CHECKS = ("tree", "history", "identities", "merges")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m release.private_check",
        description="Check a repository, or a directory of dumped text, for private material.",
    )
    parser.add_argument("--repo", default=".")
    parser.add_argument("--since")
    parser.add_argument("--checks", default="tree,history,identities")
    parser.add_argument("--public-name")
    parser.add_argument("--public-email")
    parser.add_argument("--identity-kinds", action="store_true")
    parser.add_argument("--list-digest", action="store_true")
    parser.add_argument("--files")
    return parser


def _report(results: Sequence[_Result]) -> int:
    hits = [hit for result in results for hit in result.hits]
    commits = max((result.commits for result in results), default=0)
    tags = max((result.tags for result in results), default=0)
    files = sum(result.files for result in results)
    print(f"scanned: {commits} commits, {tags} tags, {files} files")
    kinds = Counter(hit.kind for hit in hits)
    for kind in sorted(kinds):
        print(f"{kind}: {kinds[kind]}")
    public: Counter[str] = Counter()
    for result in results:
        public.update(result.public)
    for kind in ("home", "address", "host"):
        if public[kind]:
            print(f"{kind} (public by Decision 3): {public[kind]}")
    at = Counter((hit.kind, hit.location) for hit in hits)
    for hit in hits:
        count = at[hit.kind, hit.location]
        print(f"{hit.kind} {hit.location} entry {hit.entry}, {count} at this location")
    return 1 if hits else 0


def _check(args: argparse.Namespace) -> int:
    repo = Path(args.repo)
    if args.identity_kinds:
        for kind, count in identity_kinds(repo).items():
            print(f"{kind}: {count}")
        return 0
    if args.list_digest:
        entries = private_list(repo)
        digest = list_digest(entries, list_key(repo))
        print(f"# private-list: {len(entries)} entries, hmac-sha256 {digest}")
        return 0
    places = _repository_places(repo)
    if args.files is not None:
        places.append(Path(args.files).resolve())  # nor inside the dumped directory
    lists = _load_lists(repo, places)
    if set(lists.private) & (set(lists.tree) | set(lists.public)):
        print("a private entry is on a public list", file=sys.stderr)
        return 2
    if args.files is None:
        if not args.public_name or not args.public_email:
            print("error: --public-name and --public-email are required", file=sys.stderr)
            return 2
        identity = f"{args.public_name}\n{args.public_email}".casefold()
        if any(entry in identity for entry in lists.private + lists.tree):
            print("a private entry is in the public identity", file=sys.stderr)
            return 2
    checks = [name for name in args.checks.split(",") if name]
    if not checks or any(name not in _CHECKS for name in checks):
        print("error: --checks takes tree, history, identities and merges", file=sys.stderr)
        return 2
    missed = control(lists.private, lists.tree)
    if missed:
        for kind in missed:
            print(f"control missed: {kind}")
        return 3
    if args.files is not None:
        return _report([_files(Path(args.files), lists)])
    results: list[_Result] = []
    if "tree" in checks:
        results.append(_tree(repo, lists))
    if "history" in checks:
        results.append(_history(repo, args.since, lists))
    if "identities" in checks:
        results.append(_identities(repo, args.since, args.public_name, args.public_email))
    if "merges" in checks:
        results.append(_merges(repo, args.since, lists))
    return _report(results)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as stop:
        return 0 if stop.code in (0, None) else 2
    try:
        return _check(args)
    except PrivateListError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # a traceback could print a path or a value
        print(f"error: {type(error).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
