"""`kb pilot`: the pilot's D18 measure printed as one JSON line."""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import hivewise_server.pilot
from hivewise_core.errors import ConfigError, StoreError
from hivewise_harvester.cli import app

runner = CliRunner()


def test_kb_pilot_prints_one_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Path, dict[str, Any]]] = []

    def measured(directory: Path, **kw: Any) -> dict[str, object]:
        calls.append((directory, kw))
        return {"suite": "pilot-d18", "observed": False}

    monkeypatch.setattr(hivewise_server.pilot, "run", measured)
    since = "2026-11-20T00:00:00+00:00"
    result = runner.invoke(app, ["pilot", "--since", since, "--dir", str(tmp_path)])
    assert (result.exit_code, result.stdout, result.stderr) == (
        0,
        '{"suite": "pilot-d18", "observed": false}\n',
        "",
    )
    assert calls == [(tmp_path, {"since": datetime(2026, 11, 20, tzinfo=UTC)})]

    result = runner.invoke(app, ["pilot", "--dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert calls[-1] == (tmp_path, {"since": None})

    for bad in ("yesterday", "2026-11-20T00:00:00"):
        result = runner.invoke(app, ["pilot", "--since", bad, "--dir", str(tmp_path)])
        assert (result.exit_code, result.stdout, result.stderr) == (
            2,
            "",
            "--since needs an ISO time with an offset\n",
        )
    assert len(calls) == 2

    def refuse(directory: Path, **kw: Any) -> dict[str, object]:
        raise ConfigError("x is not set")

    monkeypatch.setattr(hivewise_server.pilot, "run", refuse)
    result = runner.invoke(app, ["pilot", "--dir", str(tmp_path)])
    assert (result.exit_code, result.stdout, result.stderr) == (1, "", "x is not set\n")


def test_kb_pilot_names_only_the_type_of_a_store_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    password = "synthetic-pw-71c2"

    def unreachable(directory: Path, **kw: Any) -> dict[str, object]:
        raise StoreError(f"cannot connect to postgresql://synthetic:{password}@127.0.0.1:1/x")

    monkeypatch.setattr(hivewise_server.pilot, "run", unreachable)
    result = runner.invoke(app, ["pilot", "--dir", str(tmp_path)])
    leaked = password in result.output
    assert not leaked
    assert (result.exit_code, result.stdout, result.stderr) == (1, "", "kb pilot: StoreError\n")


def test_kb_pilot_needs_the_team_store(tmp_path: Path) -> None:
    assert runner.invoke(app, ["init", "--dir", str(tmp_path)]).exit_code == 0
    result = runner.invoke(app, ["pilot", "--dir", str(tmp_path)])
    assert (result.exit_code, result.stdout, result.stderr) == (
        1,
        "",
        'kb pilot needs [store] adapter = "postgres"\n',
    )


def test_kb_pilot_without_the_extra_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_find_spec = importlib.util.find_spec

    def find_spec(name: str, *args: Any, **kwargs: Any) -> Any:
        return None if name == "hivewise_server" else real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)
    result = runner.invoke(app, ["pilot", "--dir", str(tmp_path)])
    message = (
        "kb pilot needs the server extra: uv sync --package hivewise-harvester --extra server\n"
    )
    assert (result.exit_code, result.stdout, result.stderr) == (1, "", message)
