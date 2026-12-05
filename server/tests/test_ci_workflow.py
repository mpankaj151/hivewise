"""The GitHub workflows, parsed: every workflow reads the repository's contents and nothing
else, hands no secret or write token to other code, runs every `run` step under bash (so
under `pipefail`) and pins every action by commit; and `ci.yml`'s test shards run every test
exactly once."""

from __future__ import annotations

import copy
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
_PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
GIT_TESTS = "adapters/git/tests"
# Not `--ignore=adapters/git/tests`: pytest never ignores an initial argument, and every
# `testpaths` entry is one, so that would run the whole suite. `--deselect` drops by node id.
REST_ARGS = f"--deselect={GIT_TESTS}"
_EXCLUDING = ("--ignore", "--deselect")


def workflows() -> dict[str, dict[str, Any]]:
    # GitHub runs .yml and .yaml alike
    return {p.name: yaml.safe_load(p.read_text()) for p in sorted(WORKFLOWS.glob("*.y*ml"))}


def _steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for job in workflow["jobs"].values() for s in job.get("steps", [])]


def _uses(workflow: dict[str, Any]) -> list[str]:
    return [s["uses"] for s in _steps(workflow) if "uses" in s]


@pytest.mark.parametrize("name", sorted(workflows()))
def test_every_workflow_reads_contents_and_nothing_else(name: str) -> None:
    workflow = workflows()[name]
    assert workflow["permissions"] == {"contents": "read"}
    assert [j for j, job in workflow["jobs"].items() if "permissions" in job] == []


@pytest.mark.parametrize("name", sorted(workflows()))
def test_no_workflow_hands_a_secret_or_a_write_token_to_other_code(name: str) -> None:
    workflow = workflows()[name]
    # PyYAML reads the key `on` as True. Never pull_request_target or workflow_run.
    assert set(workflow[True]) <= {"push", "pull_request"}
    # no reusable workflow, and no secret passed to a job
    assert [j for j, job in workflow["jobs"].items() if "uses" in job or "secrets" in job] == []
    checkouts = [s for s in _steps(workflow) if s.get("uses", "").startswith("actions/checkout@")]
    assert all(s["with"]["persist-credentials"] is False for s in checkouts)


@pytest.mark.parametrize("name", sorted(workflows()))
def test_every_run_step_runs_under_pipefail(name: str) -> None:
    # GitHub adds `-o pipefail` only when `shell: bash` is given (Global Constraints). No
    # step is told apart by how it writes a pipe: every one runs under bash.
    workflow = workflows()[name]
    assert workflow.get("defaults", {}).get("run", {}).get("shell") == "bash"
    # a job's own default overrides the workflow's for every step in that job
    assert [
        j
        for j, job in workflow["jobs"].items()
        if job.get("defaults", {}).get("run", {}).get("shell", "bash") != "bash"
    ] == []
    assert [s.get("name") for s in _steps(workflow) if s.get("shell", "bash") != "bash"] == []


@pytest.mark.parametrize("name", sorted(workflows()))
def test_every_action_is_pinned_by_commit(name: str) -> None:
    assert [u for u in _uses(workflows()[name]) if not _PINNED.match(u)] == []


def _split(args: str) -> tuple[list[str], list[str]]:
    """A shard's positional targets, and the targets its --ignore and --deselect exclude."""
    positional: list[str] = []
    excluded: list[str] = []
    tokens = shlex.split(args)
    while tokens:
        token = tokens.pop(0)
        option, _, value = token.partition("=")
        if option in _EXCLUDING:
            if not value and tokens:  # `--deselect id`, as well as `--deselect=id`
                value = tokens.pop(0)
            excluded.append(value)
        elif token.startswith("-"):
            # an option that is neither: read as an exclusion that matches no target, so
            # it is reported
            excluded.append(token)
        else:
            positional.append(token)
    return positional, excluded


def _under(target: str, scope: str) -> bool:
    path = target.partition("::")[0]
    return path == scope or path.startswith(scope.rstrip("/") + "/")


def _target_problem(target: str, root: Path) -> str | None:
    path, _, test = target.partition("::")
    file = root / path
    if not file.exists():
        return f"{target}: no such path"
    if test and f"def {test}(" not in file.read_text():
        return f"{target}: no such test"
    return None


def _repeated(targets: list[str]) -> list[str]:
    return sorted({t for t in targets if targets.count(t) > 1})


def shard_problems(shards: list[dict[str, str]], root: Path = ROOT) -> list[str]:
    """Why the shards do not run every test exactly once; [] when they do."""
    problems: list[str] = []
    names = [s["shard"] for s in shards]
    # 1. names are unique; exactly one shard's args is REST_ARGS
    if len(names) != len(set(names)):
        problems.append("a shard name is used twice")
    rest = [s for s in shards if s["args"].strip() == REST_ARGS]
    if len(rest) != 1:
        problems.append(f"{len(rest)} shards run everything but {GIT_TESTS}, not 1")
    git = [s for s in shards if s["args"].strip() != REST_ARGS]

    parsed = {s["shard"]: _split(s["args"]) for s in git}
    for shard, (positional, _) in parsed.items():
        # 2. every other shard's positional arguments lie under adapters/git/tests
        if not positional:
            problems.append(f"{shard}: names no target")
        for target in positional:
            if not _under(target, GIT_TESTS):
                problems.append(f"{shard}: {target} is not under {GIT_TESTS}")
            # 3. every positional path exists; for "file::name", `def name(` is in the file
            problem = _target_problem(target, root)
            if problem is not None:
                problems.append(f"{shard}: {problem}")

    # 4. a shard whose positional is a directory or a file and which carries --ignore or
    #    --deselect is a catch-all; the union of all catch-alls' excluded targets equals the
    #    set of every other git shard's positional targets, and no target is named twice
    catch_alls = {shard: split for shard, split in parsed.items() if split[1]}
    for shard, (positional, dropped) in catch_alls.items():
        if len(positional) != 1 or "::" in positional[0]:
            problems.append(f"{shard}: a catch-all names one directory or file")
            continue
        # an exclusion outside the catch-all's own target drops nothing it would run
        problems += [
            f"{shard}: excludes {t}, outside {positional[0]}"
            for t in dropped
            if not _under(t, positional[0])
        ]
    # 5. exactly one catch-all has the positional "adapters/git/tests"
    roots = [shard for shard, (positional, _) in catch_alls.items() if positional == [GIT_TESTS]]
    if len(roots) != 1:
        problems.append(f"{len(roots)} catch-alls name {GIT_TESTS}, not 1")
    # Ruling M4: the other targets are every git shard's positionals but the root catch-all's.
    others = [t for shard, (pos, _) in parsed.items() if shard not in roots for t in pos]
    excluded = [t for _, ex in catch_alls.values() for t in ex]
    problems += [f"{t} is named twice" for t in _repeated(others)]
    problems += [f"{t} is excluded twice" for t in _repeated(excluded)]
    problems += [f"{t} runs in no shard" for t in sorted(set(excluded) - set(others))]
    problems += [f"{t} runs twice" for t in sorted(set(others) - set(excluded))]
    return problems


def _shards() -> list[dict[str, str]]:
    return workflows()["ci.yml"]["jobs"]["test"]["strategy"]["matrix"]["include"]


def _shard(shards: list[dict[str, str]], name: str) -> dict[str, str]:
    return next(s for s in shards if s["shard"] == name)


def _without_one_ignore(shards: list[dict[str, str]]) -> list[dict[str, str]]:
    git_b = _shard(shards, "git-b")
    tokens = shlex.split(git_b["args"])
    tokens.remove(next(t for t in tokens if t.startswith("--ignore=")))
    git_b["args"] = " ".join(tokens)
    return shards


def _with_a_missing_file(shards: list[dict[str, str]]) -> list[dict[str, str]]:
    # renamed in the shard and in the catch-all alike, so only the missing file is wrong
    gone = "adapters/git/tests/test_git_adopt.py"
    for shard in shards:
        shard["args"] = shard["args"].replace(gone, "adapters/git/tests/test_git_gone.py")
    return shards


def _with_a_renamed_test(shards: list[dict[str, str]]) -> list[dict[str, str]]:
    # renamed in the shard and in the catch-all alike, so only the missing test is wrong
    test = "test_a_rewrite_killed_at_any_step_leaves_the_text_nowhere_in_the_end"
    for shard in shards:
        shard["args"] = shard["args"].replace(f"::{test}", f"::{test}_renamed")
    return shards


def _with_a_target_named_twice(shards: list[dict[str, str]]) -> list[dict[str, str]]:
    suites = _shard(shards, "git-remote-suites")
    suites["args"] += " adapters/git/tests/test_git_adopt.py"
    return shards


def _without_the_rest_shard(shards: list[dict[str, str]]) -> list[dict[str, str]]:
    return [s for s in shards if s["shard"] != "rest"]


def test_the_shards_run_every_test_once() -> None:
    assert shard_problems(_shards()) == []


_COLLECTED = re.compile(r"^(\d+)(?:/\d+)? tests? collected\b")


def _collected(args: list[str]) -> list[str]:
    """The node ids pytest selects for `args`, checked against the count it prints."""
    # One node id per line needs exactly one -q: `addopts` is replaced, and no PYTEST_*
    # variable of the caller's (PYTEST_ADDOPTS above all) reaches the child.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-q",
            "-p",
            "no:cacheprovider",
            "--collect-only",
            *args,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, f"collection failed for {args}"
    lines = run.stdout.splitlines()
    counts = [int(m.group(1)) for line in lines if (m := _COLLECTED.match(line))]
    ids = [line for line in lines if "::" in line]
    assert len(counts) == 1 and len(ids) == counts[0], f"unreadable collection for {args}"
    return ids


def test_pytest_collects_every_test_in_exactly_one_shard() -> None:
    # The table read as pytest reads it, which is not always as it reads: an `--ignore` of a
    # `testpaths` entry ignores nothing.
    every = _collected([])
    assert every != []
    ran = [test for s in _shards() for test in _collected(shlex.split(s["args"]))]
    assert len(ran) == len(every) and sorted(ran) == sorted(every)


def test_a_shard_table_that_drops_a_test_is_reported() -> None:  # the suite's own bite
    for mutate in (
        _without_one_ignore,
        _with_a_missing_file,
        _with_a_renamed_test,
        _with_a_target_named_twice,
        _without_the_rest_shard,
    ):
        assert shard_problems(mutate(copy.deepcopy(_shards()))) != [], mutate.__name__


def test_the_test_job_cannot_run_for_six_hours_or_stop_at_the_first_failure() -> None:
    job = workflows()["ci.yml"]["jobs"]["test"]
    assert job["strategy"]["fail-fast"] is False and job["timeout-minutes"] == 60


def test_the_gate_job_needs_every_other_job() -> None:
    jobs = workflows()["ci.yml"]["jobs"]
    assert sorted(jobs["gate"]["needs"]) == sorted(set(jobs) - {"gate"})
    assert jobs["gate"]["if"] == "always()" and jobs["gate"]["name"] == "gate"


def test_ci_builds_the_wheels_and_checks_their_licence() -> None:
    steps = "\n".join(str(s.get("run", "")) for s in workflows()["ci.yml"]["jobs"]["lint"]["steps"])
    assert "uv build --all-packages --wheel" in steps and "licenses/LICENSE" in steps


# The checks a branch rule on main requires (Task 14): `gate` covers ci.yml's jobs only.
REQUIRED_CHECKS = ("gate", "scan", "chart (helm v3.22.1)", "chart (helm v4.3.2)")


def test_the_required_checks_are_the_jobs_that_gate_a_merge() -> None:
    found = workflows()
    assert found["ci.yml"]["jobs"]["gate"]["name"] == REQUIRED_CHECKS[0]
    assert found["secrets.yml"]["jobs"]["scan"]["name"] == REQUIRED_CHECKS[1]
    chart = found["chart.yml"]["jobs"]["chart"]
    assert chart["name"] == "chart (helm ${{ matrix.helm }})"
    names = [f"chart (helm {m['helm']})" for m in chart["strategy"]["matrix"]["include"]]
    assert names == list(REQUIRED_CHECKS[2:])
    for name in ("ci.yml", "secrets.yml", "chart.yml"):
        assert "pull_request" in found[name][True]  # PyYAML reads the key `on` as True
