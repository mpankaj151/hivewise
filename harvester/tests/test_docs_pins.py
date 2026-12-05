"""The public docs, pinned to the code: every `kb` command and flag they name exists, every
link resolves inside the repository, no destructive command stands without the condition it
needs (the Docs rule), and the chart values, versions and connection rules the deploy guide
and the limits state are the ones the tree has."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any

import pytest
import typer

from hivewise_harvester.cli import app

ROOT = Path(__file__).resolve().parents[2]
PUBLIC_DOCS = (
    "README.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "docs/install.md",
    "docs/limits.md",
    "docs/deploy-kubernetes.md",
    "docs/reference.md",
    "docs/upgrading-from-pre-releases.md",
)
_SPAN = re.compile(r"`([^`\n]+)`")
_LINK = re.compile(r"\]\(([^)#\s]+)(#[^)\s]*)?\)")
DESTRUCTIVE = (
    "kb forget",
    "--discard-unpushed",
    "kb import --restore",
    "helm uninstall",
    "kubectl delete",
    "down -v",
    "DROP ",
    "rm -r",
)
# What makes an inline span a destructive command someone could run, not a mention of one:
# it starts as a command does and holds one of these.
_COMMAND_START = ("kb ", "uv run ", "helm ", "kubectl ", "docker ", "rm ", "psql ", "DROP ")
_RUNNABLE = (
    "--yes",
    "--discard-unpushed",
    "import --restore",
    "helm uninstall",
    "kubectl delete",
    "down -v",
    "rm -r",
    "DROP ",
)
_CONDITION = re.compile(r"\bOnly | only when | only if ")
_FENCE = re.compile(r"^\s*(```|~~~)")
# A Markdown heading is neither a paragraph nor a list item, so it can hold no condition and
# the Docs rule does not read it (ruling PF-I1).
_HEADING = re.compile(r"^ {0,3}#{1,6} ")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")
_FLAG = re.compile(r"--[A-Za-z0-9][A-Za-z0-9-]*")
_VALUE_PATH = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:\.[A-Za-z][A-Za-z0-9]*){1,2}$")
SCHEMA = ROOT / "deploy/helm/hivewise/values.schema.json"


def commands() -> dict[tuple[str, ...], set[str]]:
    """Every kb command path -> its option names, read from the Typer app (via
    typer.main.get_command and click's own walk of groups)."""
    found: dict[tuple[str, ...], set[str]] = {}

    def walk(command: Any, path: tuple[str, ...]) -> None:
        options = {
            name
            for param in command.params
            if param.param_type_name == "option"
            for name in (*param.opts, *param.secondary_opts)
        }
        # click adds --help to every command and group
        found[path] = options | {"--help"}
        for name, sub in getattr(command, "commands", {}).items():
            walk(sub, (*path, name))

    walk(typer.main.get_command(app), ())
    return found


def _fenced(lines: list[str]) -> list[bool]:
    """For each line, whether it is a fence or inside a fenced block."""
    inside: list[bool] = []
    marker = ""
    for line in lines:
        fence = _FENCE.match(line)
        if marker:
            inside.append(True)
            if fence and fence.group(1) == marker:
                marker = ""
        elif fence:
            marker = fence.group(1)
            inside.append(True)
        else:
            inside.append(False)
    return inside


def _words(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:  # an unbalanced quote: words as written
        return text.split()


def kb_spans(text: str) -> list[list[str]]:
    """Each inline code span or code-block line that starts with `kb ` or `uv run kb `, as words."""
    lines = text.splitlines()
    candidates: list[str] = []
    for line, fenced in zip(lines, _fenced(lines), strict=True):
        if not fenced:
            candidates.extend(_SPAN.findall(line))
        elif not _FENCE.match(line):
            candidates.append(line.strip())
    return [
        _words(c.removeprefix("uv run ")) for c in candidates if c.startswith(("kb ", "uv run kb "))
    ]


def _placeholder(word: str) -> bool:
    return (word.startswith("<") and word.endswith(">")) or (word.isalpha() and word.isupper())


def unknown_commands(text: str) -> list[str]:
    """Each kb span whose leading words name no command, or which holds a `--flag` its
    command does not have. A word in <angle brackets> or CAPITALS is a placeholder."""
    known = commands()
    unknown: list[str] = []
    for words in kb_spans(text):
        args = words[1:]
        path: tuple[str, ...] = ()
        while len(path) < len(args) and (*path, args[len(path)]) in known:
            path = (*path, args[len(path)])
        rest = args[len(path) :]
        if not path:
            # `kb <command>`: no command is named, so there is nothing to check
            if not (args and _placeholder(args[0])):
                unknown.append(" ".join(words))
            continue
        group = any(p[: len(path)] == path and len(p) > len(path) for p in known)
        if group and rest and not rest[0].startswith("-") and not _placeholder(rest[0]):
            unknown.append(" ".join(words))  # a subcommand the group does not have
            continue
        flags = {match.group(0) for word in rest if (match := _FLAG.match(word.lstrip("[(")))}
        if flags - known[path]:
            unknown.append(" ".join(words))
    return unknown


def _block_of(lines: list[str], index: int) -> str:
    """The paragraph or list item that holds line `index`: the run of non-blank lines around
    it, a list item ending where the next one begins."""
    start = index
    while start > 0 and lines[start - 1].strip() and not _LIST_ITEM.match(lines[start]):
        start -= 1
    end = index + 1
    while end < len(lines) and lines[end].strip() and not _LIST_ITEM.match(lines[end]):
        end += 1
    return " ".join(line.strip() for line in lines[start:end])


def destructive(text: str) -> list[tuple[int, bool]]:
    """(line number, conditioned) for each destructive command the text holds:
    1. each fenced block holding a DESTRUCTIVE word, at its opening fence; conditioned when
       the non-blank line before the fence matches _CONDITION.
    2. each inline span that starts with a _COMMAND_START word and holds a _RUNNABLE word,
       at its own line; conditioned when its paragraph or list item (the run of non-blank
       lines around it, a list item ending where the next one begins) matches _CONDITION.
       A heading line is skipped (ruling PF-I1)."""
    lines = text.splitlines()
    fenced = _fenced(lines)
    found: list[tuple[int, bool]] = []
    i = 0
    while i < len(lines):
        if fenced[i]:
            opening = i
            i += 1
            while i < len(lines) and not _FENCE.match(lines[i]):
                i += 1
            body = "\n".join(lines[opening + 1 : i])
            if any(word in body for word in DESTRUCTIVE):
                before = next((b for b in reversed(lines[:opening]) if b.strip()), "")
                found.append((opening + 1, bool(_CONDITION.search(before))))
            i += 1  # past the closing fence
            continue
        if not _HEADING.match(lines[i]):
            for span in _SPAN.findall(lines[i]):
                if span.startswith(_COMMAND_START) and any(w in span for w in _RUNNABLE):
                    found.append((i + 1, bool(_CONDITION.search(_block_of(lines, i)))))
        i += 1
    return found


def unconditional(text: str) -> list[int]:
    """The line number of each entry of `destructive(text)` that is not conditioned."""
    return [line for line, conditioned in destructive(text) if not conditioned]


def value_paths(text: str) -> list[str]:
    """Each inline span of the form a.b or a.b.c whose first word is a top-level chart value."""
    top = json.loads(SCHEMA.read_text())["properties"]
    return [s for s in _SPAN.findall(text) if _VALUE_PATH.match(s) and s.split(".")[0] in top]


def _in_schema(schema: dict[str, Any], path: str) -> bool:
    node = schema
    for key in path.split("."):
        if key not in node.get("properties", {}):
            return False
        node = node["properties"][key]
    return True


@pytest.mark.parametrize("name", PUBLIC_DOCS)
def test_every_kb_command_a_doc_names_exists(name: str) -> None:
    assert unknown_commands((ROOT / name).read_text()) == []


@pytest.mark.parametrize("name", PUBLIC_DOCS)
def test_every_link_resolves_inside_the_repository(name: str) -> None:
    base = (ROOT / name).parent
    for target, _ in _LINK.findall((ROOT / name).read_text()):
        if not target.startswith(("http://", "https://", "mailto:")):
            assert (base / target).resolve().is_relative_to(ROOT) and (base / target).exists()


@pytest.mark.parametrize("name", PUBLIC_DOCS)
def test_no_destructive_command_without_its_condition(name: str) -> None:
    assert unconditional((ROOT / name).read_text()) == []


def test_the_destructive_check_reads_the_commands_the_reference_holds() -> None:
    # the reference holds its destructive commands as inline spans, not fenced blocks; a
    # check that read blocks only would pass it whatever it said
    found = destructive((ROOT / "docs/reference.md").read_text())
    assert len(found) >= 3 and all(conditioned for _, conditioned in found)


def test_the_docs_say_what_connection_the_store_needs() -> None:
    limits = (ROOT / "docs/limits.md").read_text()
    guide = (ROOT / "docs/deploy-kubernetes.md").read_text()
    for doc in (limits, guide):
        assert "direct or session-mode connection" in doc and "transaction-mode pooler" in doc
    assert "non-superuser" in guide and "non-superuser" in limits


def test_every_chart_value_the_guide_names_is_in_the_schema() -> None:
    schema = json.loads(SCHEMA.read_text())
    named = value_paths((ROOT / "docs/deploy-kubernetes.md").read_text())
    assert len(named) >= 12
    assert [p for p in named if not _in_schema(schema, p)] == []


def test_the_guide_names_every_required_value_and_secret_key() -> None:
    guide = (ROOT / "docs/deploy-kubernetes.md").read_text()
    for needed in (
        "image.repository",
        "existingSecret",
        "config.kbToml",
        "secretKeys.pgDsn",
        "secretKeys.sessionSecret",
        "ingress.rateLimitAnnotations",
        "ingress.tlsSecretName",
        "worker.enabled",
        "networkPolicy.serverFrom",
        "HIVEWISE_PG_DSN",
        "HIVEWISE_SESSION_SECRET",
    ):
        assert f"`{needed}`" in guide


def test_the_docs_state_the_versions_the_code_has() -> None:
    limits = (ROOT / "docs/limits.md").read_text()
    assert "PostgreSQL 16" in limits and "git 2.54" in (ROOT / "docs/install.md").read_text()
    chart = (ROOT / "deploy/helm/hivewise/Chart.yaml").read_text()
    assert 'appVersion: "1.0.0rc1"' in chart and "1.0.0rc1" in (ROOT / "README.md").read_text()


# A package-index install of a Hivewise package: none is published, so such a line would fetch
# whatever someone else registered under the name (the final review's I-2).
_INDEX_INSTALL = re.compile(r"pip install[^\n`]*hivewise")


def index_installs() -> list[str]:
    """Each public doc and each harvester source file holding `_INDEX_INSTALL`, by path."""
    paths = [ROOT / name for name in PUBLIC_DOCS]
    paths += sorted((ROOT / "harvester/hivewise_harvester").rglob("*.py"))
    return [
        path.relative_to(ROOT).as_posix()
        for path in paths
        if _INDEX_INSTALL.search(path.read_text())
    ]


def test_no_doc_or_refusal_installs_hivewise_from_a_package_index() -> None:
    assert index_installs() == []
    # the control: the form the CLI used to print is caught, the clone's form is not
    assert _INDEX_INSTALL.search("needs the extra: uv pip install 'hivewise-harvester[git]'")
    assert not _INDEX_INSTALL.search("uv sync --package hivewise-harvester --extra git")


def test_the_security_policy_says_how_to_report_and_publishes_no_address() -> None:
    policy = (ROOT / "SECURITY.md").read_text()
    assert "Report a vulnerability" in policy and "@" not in policy


def test_the_checks_catch_what_they_look_for() -> None:  # the suite's own bite
    assert unknown_commands("Run `kb frobnicate` first.") != []
    assert unknown_commands("Run `kb status --no-such-flag`.") != []
    assert unknown_commands("Run `kb status`.") == []
    assert unconditional("Clean up:\n\n```\nkb forget --person solo --yes\n```\n") == [3]
    block = "```\nkb forget --person solo --yes\n```\n"
    only_when = "Only when the person authored nothing:\n\n" + block
    assert unconditional(only_when) == []
    # an inline span, in a paragraph and in a list item
    assert unconditional("To clean up, run `kb forget --person solo --yes`.\n") == [1]
    conditioned = "Run `kb forget --person solo --yes` only when the person authored nothing.\n"
    assert unconditional(conditioned) == []
    items = "- Only if nothing is unpushed.\n- Then `kb store reclone --discard-unpushed`.\n"
    assert unconditional(items) == [2]
    # and a list item ends where the next one begins, so the next one's condition is not its own
    items = "- Then `kb store reclone --discard-unpushed`.\n- Only if nothing is unpushed.\n"
    assert unconditional(items) == [1]
    assert unconditional("The volume goes with `docker compose down -v`.\n") == [1]
    assert unconditional("`kubectl delete namespace kb` removes it.\n") == [1]
    # a mention of a flag or a command is not a runnable command
    mention = "The flag `--discard-unpushed` drops local writes; `kb forget` erases.\n"
    assert unconditional(mention) == []
    # a heading is neither a paragraph nor a list item (ruling PF-I1)
    assert unconditional("## Restoring: `kb import --restore`\n") == []
