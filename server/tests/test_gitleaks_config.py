"""The secret scan's config and its two ignore files, parsed: the default rules are kept; the
allowlist exempts named fixture files only, each block with its reason; every ignored finding
is one fingerprint of its file's form under a comment giving its reason; and the `secrets`
workflow scans the history with commit-form entries only, then a one-commit snapshot of the
tree, after a control that proves the scan can fail."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
CONFIG = tomllib.loads((ROOT / ".gitleaks.toml").read_text())
SNAPSHOT_IGNORE = ROOT / ".gitleaksignore"  # global entries: the snapshot scan's
# commit-form entries: the history scan's only ones
HISTORY_IGNORE = ROOT / ".gitleaksignore-history"
# one file: anchored, every dot escaped as \., no wildcard
_EXACT_FILE = re.compile(r"^\^(?:[\w/-]|\\\.)+\$$")
_RULE = r"[\w-]+"
_COMMIT_ENTRY = re.compile(rf"^[0-9a-f]{{40}}:[^:\s]+:{_RULE}:[1-9][0-9]*$")
_GLOBAL_ENTRY = re.compile(rf"^[^:\s]+:{_RULE}:[1-9][0-9]*$")
_REVOKED = re.compile(
    r"^# revoked: ([\w-]+) at ([0-9a-f]{7,40}), revoked \d{4}-\d{2}-\d{2}, confirmed by the user$"
)


def workflows() -> dict[str, dict[str, Any]]:
    # GitHub runs .yml and .yaml alike
    return {p.name: yaml.safe_load(p.read_text()) for p in sorted(WORKFLOWS.glob("*.y*ml"))}


def test_the_default_rules_are_kept() -> None:
    assert CONFIG["extend"] == {"useDefault": True}
    assert "rules" not in CONFIG  # no rule is redefined or switched off


def test_the_allowlist_is_by_path_only_and_every_block_says_why() -> None:
    assert "allowlist" not in CONFIG  # the form gitleaks replaced in v8.25.0
    for block in CONFIG.get("allowlists", []):
        assert set(block) == {"description", "paths"}
        assert len(block["description"]) >= 40
        assert block["paths"] and all(_EXACT_FILE.match(p) for p in block["paths"])


def test_every_allowlisted_path_is_a_fixture_and_none_is_under_docs() -> None:
    for block in CONFIG.get("allowlists", []):
        for pattern in block["paths"]:
            path = pattern[1:-1].replace("\\", "")
            assert not path.startswith("docs/")
            assert "/tests/" in "/" + path or path.startswith("evals/hivewise_evals/")


def _entry_problem(entry: str, above: str, form: str) -> bool:
    shape = _COMMIT_ENTRY if form == "commit" else _GLOBAL_ENTRY
    if not shape.match(entry):
        return True
    if not above.startswith("# ") or len(above) < 20:
        return True
    if above.startswith("# revoked:"):
        revoked = _REVOKED.match(above)
        if form != "commit" or revoked is None:
            return True
        rule, short = revoked.groups()
        commit, _, rest = entry.partition(":")
        return not commit.startswith(short) or rest.split(":")[-2] != rule
    return False


def ignore_problems(text: str, form: str) -> list[int]:
    """The line number of each entry that is not one fingerprint of `form` ("commit" for
    .gitleaksignore-history, "global" for .gitleaksignore), or is not directly under a comment
    line of at least 20 characters, or is directly under a `# revoked:` line but is not the
    commit form that line names; [] when every entry is well formed."""
    lines = text.splitlines()
    return [
        number
        for number, line in enumerate(lines, start=1)
        if line.strip()
        and not line.startswith("#")
        and _entry_problem(line, lines[number - 2] if number > 1 else "", form)
    ]


def test_every_ignored_finding_is_one_fingerprint_of_its_files_form_with_its_reason() -> None:
    assert ignore_problems(HISTORY_IGNORE.read_text(), "commit") == []
    assert ignore_problems(SNAPSHOT_IGNORE.read_text(), "global") == []


def test_the_ignore_check_catches_what_it_looks_for() -> None:  # the check's own bite
    reason = "# a synthetic key in the redaction tests"
    entry = "core/tests/test_privacy_redact.py:generic-api-key:12"
    sha = "0123abc" + "0" * 33
    assert ignore_problems(f"{reason}\n{entry}\n", "global") == []
    assert ignore_problems(f"{reason}\n{sha}:{entry}\n", "commit") == []
    assert ignore_problems(f"{entry}\n", "global") == [1]  # no reason
    assert ignore_problems(f"{reason}\ncore/tests/x.py\n", "global") == [2]  # a whole file
    # not a commit
    assert ignore_problems(f"{reason}\nabc:core/tests/x.py:rule:3\n", "commit") == [2]
    # a global entry would reach every commit
    assert ignore_problems(f"{reason}\n{entry}\n", "commit") == [2]
    # a commit entry in the snapshot's file
    assert ignore_problems(f"{reason}\n{sha}:{entry}\n", "global") == [2]


def test_a_revoked_entry_is_commit_form_under_its_revoked_line() -> None:
    sha = "0123abc" + "0" * 33
    revoked = "# revoked: generic-api-key at 0123abc, revoked 2026-12-02, confirmed by the user"
    entry = "docs/x.md:generic-api-key:4"
    assert ignore_problems(f"{revoked}\n{sha}:{entry}\n", "commit") == []
    assert ignore_problems(f"{revoked}\n{entry}\n", "commit") == [2]  # global form
    other_rule = "docs/x.md:other-rule:4"
    assert ignore_problems(f"{revoked}\n{sha}:{other_rule}\n", "commit") == [2]  # another rule
    assert ignore_problems(f"{revoked}\n{'f' * 40}:{entry}\n", "commit") == [2]  # another commit
    short = "# revoked: generic-api-key at 0123abc, no date, not confirmed"
    assert ignore_problems(f"{short}\n{sha}:{entry}\n", "commit") == [2]  # not the revoked form
    # never in the snapshot's file
    assert ignore_problems(f"{revoked}\n{sha}:{entry}\n", "global") == [2]


def test_the_scan_reads_the_whole_history_and_proves_it_can_fail() -> None:
    job = workflows()["secrets.yml"]["jobs"]["scan"]
    steps = job["steps"]
    checkout = next(s for s in steps if "actions/checkout" in s.get("uses", ""))
    assert checkout["with"]["fetch-depth"] == 0
    runs = "\n".join(str(s.get("run", "")) for s in steps)
    assert "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb" in runs
    # CI reads what the checked-out commit reaches, never another branch (ruling M5c-R12-2)
    assert runs.count('--log-opts="HEAD"') == 1 and '--log-opts="--all"' not in runs
    assert "--redact" in runs
    # two scans, the history and the one-commit snapshot; neither honours a gitleaks:allow comment
    assert "git archive --format=tar HEAD" in runs and "add -A -f" in runs
    assert runs.count("--ignore-gitleaks-allow") == 2
    # the snapshot's tree must be the checkout's, or a tracked file went unscanned
    assert runs.count("rev-parse 'HEAD^{tree}'") == 2
    # the snapshot scan only
    assert runs.count("--config .gitleaks.toml --gitleaks-ignore-path .") == 1
    assert checkout["with"]["persist-credentials"] is False
    assert job["name"] == "scan"
    assert [s["name"] for s in steps if "control" in s.get("name", "")] != []


def test_the_history_scan_applies_commit_form_entries_only() -> None:  # ruling M5c-R11-1
    steps = workflows()["secrets.yml"]["jobs"]["scan"]["steps"]
    run = next(s for s in steps if s.get("name") == "history scan")["run"]
    # a bare mirror has no working tree: no .gitleaks.toml and no .gitleaksignore to read
    assert 'git clone --mirror -q "$GITHUB_WORKSPACE" "$RUNNER_TEMP/history.git"' in run
    assert "env -u GITLEAKS_CONFIG -u GITLEAKS_CONFIG_TOML" in run
    assert '--gitleaks-ignore-path "$GITHUB_WORKSPACE/.gitleaksignore-history"' in run
    # the mirror keeps the checkout's HEAD: the PR's merge commit, or main's tip
    assert '--log-opts="HEAD"' in run
    # the default rules, no path block
    assert "--config" not in run and "--baseline-path" not in run
    assert re.search(r'gitleaks git [^\n]*"\$RUNNER_TEMP/history\.git"[ \t]*$', run, re.M)
