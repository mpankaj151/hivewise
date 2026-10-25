import json
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from hivewise_core.config import Config
from hivewise_core.errors import HivewiseError
from hivewise_core.models import Completion
from hivewise_core.privacy.pipeline import Roles
from hivewise_harvester import cli
from hivewise_harvester.cli import app
from hivewise_harvester.harvest import build_roles
from hivewise_harvester.solo import open_solo

runner = CliRunner()


def run(*args: str) -> tuple[int, str]:
    result = runner.invoke(app, list(args))
    return result.exit_code, result.output


def test_init_add_search_status_forget_round_trip(tmp_path: Path) -> None:
    d = str(tmp_path)
    code, out = run("init", "--dir", d)
    assert code == 0 and (tmp_path / "kb.toml").exists() and (tmp_path / "kb.sqlite").exists()

    code, out = run("add", "Deploys happen on Tuesday.", "--topic", "deploys", "--dir", d)
    assert code == 0 and out.startswith("added "), out
    item_id = out.split()[1]

    code, out = run("add", "deploys happen on tuesday", "--dir", d)
    assert code == 0 and out.strip() == f"already present: {item_id}"

    code, out = run("search", "tuesday deploys", "--dir", d)
    assert code == 0 and item_id in out and "Deploys happen on Tuesday." in out

    code, out = run("status", "--json", "--dir", d)
    data = json.loads(out)
    assert data["counts"] == {"active": 1}
    assert data["embedding"] == {"model": "fake-hash-v1", "dimension": 64}
    assert data["text_leaves_machine"] == []

    code, out = run("forget", item_id, "--dir", d)
    assert code == 0 and "forgot" in out and "2 tombstones" in out

    code, out = run("search", "tuesday deploys", "--dir", d)
    assert code == 0 and item_id not in out and "no results" in out

    code, out = run("add", "Deploys happen on Tuesday.", "--dir", d)
    assert code == 2 and "blocked" in out


def _snapshot(directory: Path) -> tuple[dict[str, int], list[tuple[str, str | None]]]:
    solo = open_solo(directory)
    try:
        audit = [(e.action, e.item_id) for e in solo.store.query_audit()]
        return solo.store.counts_by_status(), audit
    finally:
        solo.store.close()


def test_blocked_add_writes_nothing(tmp_path: Path) -> None:
    d = str(tmp_path)
    run("init", "--dir", d)
    code, out = run("add", "Deploys happen on Tuesday.", "--dir", d)
    item_id = out.split()[1]
    run("forget", item_id, "--everyone", "--dir", d)
    before = _snapshot(tmp_path)
    assert ("put_candidate", item_id) in before[1]

    code, out = run("add", "deploys happen on tuesday", "--dir", d)
    assert code == 2
    assert out.strip() == "blocked: this claim was forgotten and cannot be re-added by this author"
    # No candidate row and no put_candidate, approve or discard event for the blocked claim.
    assert _snapshot(tmp_path) == before


def test_add_accepts_kind_project_and_explicit_valid_from(tmp_path: Path) -> None:
    d = str(tmp_path)
    run("init", "--dir", d)
    code, out = run(
        "add",
        "We chose Postgres for the ledger.",
        "--kind",
        "decision",
        "--project",
        "git@github.com:acme/ledger",
        "--valid-from",
        "2026-09-01",
        "--dir",
        d,
    )
    assert code == 0
    code, out = run("search", "ledger postgres", "--json", "--dir", d)
    [hit] = json.loads(out)
    assert hit["kind"] == "decision" and hit["project"] == "git@github.com:acme/ledger"
    assert hit["valid_from"].startswith("2026-09-01") and hit["valid_from_explicit"] is True


def test_init_refuses_to_overwrite_and_commands_need_init(tmp_path: Path) -> None:
    d = str(tmp_path)
    assert run("search", "anything", "--dir", d)[0] == 1
    assert run("init", "--dir", d)[0] == 0
    code, out = run("init", "--dir", d)
    assert code == 1 and "exists" in out


def test_forget_unknown_id_is_a_clean_error(tmp_path: Path) -> None:
    d = str(tmp_path)
    run("init", "--dir", d)
    code, out = run("forget", "01ARZ3NDEKTSV4RRFFQ69G5FAV", "--dir", d)
    assert code == 1 and "not found" in out.lower()


def _rewrite_config(directory: Path, old: str, new: str) -> None:
    path = directory / "kb.toml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_malformed_solo_scope_is_a_clean_config_error(tmp_path: Path) -> None:
    d = str(tmp_path)
    run("init", "--dir", d)
    _rewrite_config(tmp_path, 'scope = "person:solo"', 'scope = "bogus-scope"')
    code, out = run("status", "--dir", d)
    assert code == 1 and "scope" in out, out
    assert "bogus-scope" not in out and "Traceback" not in out


def test_empty_display_name_is_a_clean_config_error(tmp_path: Path) -> None:
    d = str(tmp_path)
    run("init", "--dir", d)
    _rewrite_config(tmp_path, 'display_name = "Me"', 'display_name = ""')
    code, out = run("status", "--dir", d)
    assert code == 1 and "display_name" in out, out
    assert "input_value" not in out and "Traceback" not in out


def test_kb_and_hive_scripts_are_registered() -> None:
    names = {
        ep.name
        for ep in entry_points(group="console_scripts")
        if ep.value.startswith("hivewise_harvester")
    }
    assert {"kb", "hive"} <= names


def _harvest(*args: str) -> tuple[int, list[str], str]:
    result = runner.invoke(app, ["harvest", *args])
    return result.exit_code, result.stdout.splitlines(), result.stderr


def _harvest_dir(tmp_path: Path) -> Path:
    """kb init, with sessions read from empty directories and memory from tmp_path/memory."""
    run("init", "--dir", str(tmp_path))
    _rewrite_config(
        tmp_path,
        'claude_projects_dir = "~/.claude/projects"',
        f'claude_projects_dir = "{tmp_path / "claude"}"',
    )
    _rewrite_config(
        tmp_path,
        'codex_sessions_dir = "~/.codex/sessions"',
        f'codex_sessions_dir = "{tmp_path / "codex"}"',
    )
    _rewrite_config(
        tmp_path,
        'session_browser_dir = "~/.session-browser"',
        f'session_browser_dir = "{tmp_path / "session-browser"}"',
    )
    memory = tmp_path / "memory"
    memory.mkdir()
    _rewrite_config(tmp_path, 'roots = ["~/.claude/projects/*/memory"]', f'roots = ["{memory}"]')
    return memory


def test_kb_harvest_with_memory_fixture_prints_counts(tmp_path: Path) -> None:
    d = str(tmp_path)
    memory = _harvest_dir(tmp_path)
    (memory / "deploys.md").write_text("---\nname: deploys\n---\nDeploys run on Tuesday. Ask ops.")
    (memory / "releases.md").write_text("Releases ship from main. Tag them first.\n")

    code, lines, _ = _harvest("--dir", d)
    assert code == 0, lines
    assert lines == [
        "sessions: 0 documents, 0 candidates queued, 0 already known, 0 waiting",
        "memory: 2 documents, 2 candidates queued, 0 already known, 0 waiting",
    ]
    status_file = tmp_path / "harvest-status.json"
    status = json.loads(status_file.read_text())
    assert status["sources"]["memory"]["candidates"] == 2
    assert set(status["spend"]) == {"extract", "redact", "screen"}
    code, out = run("status", "--json", "--dir", d)
    assert json.loads(out)["pending_candidates"] == 2

    # The cursor moved, so a second run finds nothing new.
    code, lines, _ = _harvest("--dir", d)
    assert code == 0
    assert lines[1] == "memory: 0 documents, 0 candidates queued, 0 already known, 0 waiting"

    (memory / "oncall.md").write_text("On-call rotates every Monday. Swap in the channel.\n")
    before = status_file.read_bytes()
    code, lines, _ = _harvest("--source", "memory", "--dry-run", "--dir", d)
    assert code == 0
    assert lines == [
        "memory: 1 documents, 1 candidates queued, 0 already known, 0 waiting",
        "dry run: nothing written",
    ]
    assert status_file.read_bytes() == before
    code, out = run("status", "--json", "--dir", d)
    assert json.loads(out)["pending_candidates"] == 2


def test_kb_harvest_stops_on_budget_and_exits_1_on_a_model_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = str(tmp_path)
    memory = _harvest_dir(tmp_path)
    (memory / "deploys.md").write_text("Deploys run on Tuesday. Ask ops.\n")

    code, lines, err = _harvest("--source", "nope", "--dir", d)
    assert code == 1 and "nope" in err and lines == []

    _rewrite_config(tmp_path, "extract = 200000", "extract = 0")
    code, lines, _ = _harvest("--source", "memory", "--dir", d)
    assert code == 0
    assert lines == [
        "memory: 0 documents, 0 candidates queued, 0 already known, 0 waiting",
        "stopped early: budget:extract",
    ]
    _rewrite_config(tmp_path, "extract = 0", "extract = 200000")

    class Down:
        model_id = "down"

        def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
            raise HivewiseError("completion request failed: 503")

    def down_roles(config: Config) -> Roles:
        built = build_roles(config)
        built.screen = Down()
        return built

    monkeypatch.setattr(cli, "build_roles", down_roles)
    code, lines, err = _harvest("--source", "memory", "--dir", d)
    assert code == 1
    assert lines == [
        "memory: 0 documents, 0 candidates queued, 0 already known, 0 waiting",
        "stopped early: model:HivewiseError",
    ]
    assert "503" not in err and "Traceback" not in err
