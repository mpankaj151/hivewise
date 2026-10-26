"""The M2 exit, end to end and offline: a harvested claim, once accepted, is answered over
MCP, and a planted synthetic secret reaches neither a file the knowledge base writes nor the
answer.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.client import Client
from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent
from typer.testing import CliRunner

from hivewise_harvester.cli import app
from hivewise_harvester.mcp_server import build_server
from hivewise_harvester.solo import open_solo

runner = CliRunner()

E2E_FIXTURES = Path(__file__).parent / "fixtures" / "e2e"
# An AKIA-shaped key that is obviously synthetic, written into the memory file below.
SECRET = "AKIA" + "FAKESERVING00001"
# SECRET, its vendor prefix, and the synthetic values the e2e session fixture plants (see
# test_cli.py's PLANTED). None may reach a file under the KB directory, an output or the answer.
PLANTED = (SECRET, "AKIA", "alice@example.com", "sk-ant-api03-")
QUESTION = "When does the billing deploy window open?"


def _no_network(*args: object, **kwargs: object) -> None:
    raise AssertionError("the offline loop opened a network connection")


def _kb(*args: str) -> tuple[int, str, str]:
    result = runner.invoke(app, list(args))
    return result.exit_code, result.stdout, result.stderr


def _point_sources_at(kb: Path, sources: Path) -> None:
    """Read every session CLI and the memory files from under `sources`, never from `~`."""
    path = kb / "kb.toml"
    text = path.read_text()
    for old, new in (
        ('claude_projects_dir = "~/.claude/projects"', f'"{sources / "claude"}"'),
        ('codex_sessions_dir = "~/.codex/sessions"', f'"{sources / "codex"}"'),
        ('copilot_state_dir = "~/.copilot/session-state"', f'"{sources / "copilot"}"'),
        ('opencode_db = "~/.local/share/opencode/opencode.db"', f'"{sources / "opencode.db"}"'),
        ('session_browser_dir = "~/.session-browser"', f'"{sources / "session-browser"}"'),
        ('roots = ["~/.claude/projects/*/memory"]', f'["{sources / "memory"}"]'),
    ):
        assert old in text, old
        key = old.split(" = ", 1)[0]
        text = text.replace(old, f"{key} = {new}")
    path.write_text(text)


def _answer(server: MCPServer, question: str) -> CallToolResult:
    async def go() -> CallToolResult:
        async with Client(server) as client:
            return await client.call_tool("kb_answer", {"question": question})

    return anyio.run(go)


def _dump_everything(directory: Path) -> bytes:
    """Every byte of every file under `directory`: the store with its WAL and shared-memory
    files when present, kb.toml, harvest-status.json and any needs-review record."""
    return b"".join(path.read_bytes() for path in sorted(directory.rglob("*")) if path.is_file())


def test_harvest_accept_then_answer_over_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    # The sources sit beside the KB directory, so scanning the KB directory scans only what
    # Hivewise wrote.
    kb, sources = tmp_path / "kb", tmp_path / "sources"
    outputs: list[str] = []

    code, out, err = _kb("init", "--dir", str(kb))
    assert code == 0, err
    _point_sources_at(kb, sources)
    # One Claude Code session, planting an email and an Anthropic-shaped key, and one memory
    # file planting SECRET. The memory file's first sentence, which the offline extractor
    # keeps as the claim, holds both the Tuesday fact and the key.
    shutil.copytree(E2E_FIXTURES / "claude", sources / "claude")
    (sources / "codex").mkdir()
    (sources / "memory").mkdir()
    (sources / "memory" / "deploys.md").write_text(
        "The billing deploy window opens every Tuesday at 10:00 UTC and the deploy job signs "
        f"in with aws_access_key_id = {SECRET}. Rollbacks are announced in the deploys channel.\n"
    )
    # Older than the two-hour settle window, so the session is harvested on this run.
    settled = (datetime.now(UTC) - timedelta(hours=3)).timestamp()
    for path in sources.rglob("*"):
        os.utime(path, (settled, settled))

    code, out, err = _kb("harvest", "--dir", str(kb))
    outputs += [out, err]
    assert (code, out.splitlines()) == (
        0,
        [
            "sessions: 1 documents, 1 candidates queued, 0 already known, 0 waiting",
            "memory: 1 documents, 1 candidates queued, 0 already known, 0 waiting",
        ],
    )

    code, out, err = _kb("review", "list", "--json", "--dir", str(kb))
    outputs += [out, err]
    by_type = {doc["source_type"]: doc for doc in json.loads(out)}
    assert set(by_type) == {"session", "memory"}
    memory = by_type["memory"]
    assert memory["flagged"] == []
    [item] = memory["items"]
    item_id, claim = item["core"]["id"], item["core"]["claim"]
    # The key was masked before extraction saw the text.
    assert "Tuesday" in claim and "[REDACTED:aws-key]" in claim

    # Accept only the memory document: its claim is the one live item, so it ranks first and
    # the offline answer, which quotes the first retrieved item, cites it.
    code, out, err = _kb("review", "accept", memory["key"], "--dir", str(kb))
    outputs += [out, err]
    assert (code, out.splitlines()) == (0, [f"written {item_id}"])

    solo = open_solo(kb)
    try:
        result = _answer(build_server(solo), QUESTION)
    finally:
        solo.store.close()
    assert not result.is_error, result.content
    answer: dict[str, Any] = result.structured_content or {}
    assert answer["status"] == "answered" and any(
        "Tuesday" in c["claim"] for c in answer["citations"]
    )
    assert [c["id"] for c in answer["citations"]] == [item_id]
    assert answer["answer"] == claim and 0.0 < answer["confidence"] <= 1.0

    # The store is closed, so its files hold everything written.
    payload = json.dumps(answer) + "".join(
        part.text for part in result.content if isinstance(part, TextContent)
    )
    written = _dump_everything(kb)
    assert (kb / "harvest-status.json").is_file() and (kb / "kb.sqlite").is_file()
    for planted in PLANTED:
        assert planted.encode() not in written, planted
        assert planted not in payload, planted
        assert all(planted not in text for text in outputs), planted
