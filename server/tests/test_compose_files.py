"""The Docker Compose tier's files, read as text: PyYAML is now in the lock's dev group, but
these hand-written files keep one fact on a line, which a line match reads. The services
run as the Helm chart's pods do. The worker service is a profile that waits for the server,
no compose file holds a secret, every published port is on loopback, the e2e stack takes no
host secret, and kb.toml's commented example is a valid config once uncommented."""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from hivewise_core.config import Config
from hivewise_server.worker import build_connectors

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "deploy" / "compose"
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.e2e.yml")
EXAMPLE_START = "# >>> example: team sources, the worker and the notifier"
EXAMPLE_END = "# <<< example"

# A service key (indented exactly two spaces) or a top-level key (column 0).
_NEXT_KEY = re.compile(r"^(?:  )?[^\s#]")
_SECRET_LINE = re.compile(r"^\s+(\w*(?:TOKEN|PASSWORD|SECRET|KEY|DSN)\w*):\s*(.+)$")
# An interpolation with a literal fallback: `${NAME:-value}` with a value.
_LITERAL_DEFAULT = re.compile(r"\$\{\w+:-[^}]")
_PORTS_KEY = re.compile(r"^(\s*)ports:\s*(.*)$")
# The variables the e2e stack blanks, so it never takes the host's (an operator's real
# model, Slack, SMTP or OIDC secret).
E2E_BLANKED = (
    "HIVEWISE_MODEL_API_KEY",
    "HIVEWISE_EMBED_API_KEY",
    "HIVEWISE_SLACK_BOT_TOKEN",
    "HIVEWISE_SMTP_PASSWORD",
    "HIVEWISE_OIDC_CLIENT_SECRET",
)


def _service_block(text: str, name: str) -> str:
    """The lines of the service `name`, from its own line up to the next service or
    top-level key."""
    lines = text.splitlines()
    start = lines.index(f"  {name}:")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if _NEXT_KEY.match(lines[index]):
            end = index
            break
    return "\n".join(lines[start:end]) + "\n"


def _settings(block: str) -> list[str]:
    """The block's lines that are not comments, stripped."""
    lines = (line.strip() for line in block.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _example_lines(text: str) -> tuple[list[str], int, int]:
    lines = text.splitlines()
    start = lines.index(EXAMPLE_START)
    end = lines.index(EXAMPLE_END)
    assert start < end
    return lines, start, end


def _uncomment(line: str) -> str:
    if line == "#":
        return ""
    assert line.startswith("# ")
    return line[2:]


def _example_config() -> Config:
    """kb.toml with its commented example uncommented."""
    lines, start, end = _example_lines((COMPOSE / "kb.toml").read_text())
    example = lines[start + 1 : end]
    uncommented = [*lines[: start + 1], *map(_uncomment, example), *lines[end:]]
    return Config.model_validate(tomllib.loads("\n".join(uncommented) + "\n"))


def test_the_worker_service_is_a_profile_that_waits_for_the_server() -> None:
    text = (COMPOSE / "docker-compose.yml").read_text()
    block = _service_block(text, "worker")
    assert "\n  server:" not in block
    assert 'profiles: ["worker"]' in block
    assert 'command: ["worker", "--dir", "/config"]' in block
    # It waits for the server (which runs the migrations), not merely for Postgres.
    assert "    depends_on:\n      server:\n        condition: service_healthy\n" in block
    assert "/data/meetings:ro" in block
    assert "./kb.toml:/config/kb.toml:ro" in block
    assert "restart: unless-stopped" in block
    settings = _settings(block)
    # Straight to Postgres, never through a pooler: the worker holds a session lock.
    dsn = "HIVEWISE_PG_DSN: postgresql://hivewise:${POSTGRES_PASSWORD}@postgres:5432/hivewise"
    assert dsn in settings
    assert any(line.startswith("HIVEWISE_SESSION_SECRET: ${") for line in settings)
    for name in [
        "HIVEWISE_SLACK_BOT_TOKEN",
        "HIVEWISE_SMTP_PASSWORD",
        "HIVEWISE_MODEL_API_KEY",
        "HIVEWISE_EMBED_API_KEY",
    ]:
        assert f"{name}: ${{{name}:-}}" in settings, name
    # The worker never signs anyone in, so it is not given the OIDC client secret.
    assert not any("HIVEWISE_OIDC_CLIENT_SECRET" in line for line in settings)


def test_the_server_reads_the_model_keys_from_the_environment() -> None:
    block = _service_block((COMPOSE / "docker-compose.yml").read_text(), "server")
    for name in ["HIVEWISE_MODEL_API_KEY", "HIVEWISE_EMBED_API_KEY"]:
        assert f"{name}: ${{{name}:-}}" in block, name


def test_the_server_takes_the_slack_secrets_and_the_worker_no_signing_secret() -> None:
    text = (COMPOSE / "docker-compose.yml").read_text()
    server = _settings(_service_block(text, "server"))
    for name in ["HIVEWISE_SLACK_BOT_TOKEN", "HIVEWISE_SLACK_SIGNING_SECRET"]:
        assert f"{name}: ${{{name}:-}}" in server, name
    # The worker verifies no Slack request, so it never holds the signing secret.
    assert "HIVEWISE_SLACK_SIGNING_SECRET" not in _service_block(text, "worker")
    e2e = (COMPOSE / "docker-compose.e2e.yml").read_text()
    assert 'HIVEWISE_SLACK_SIGNING_SECRET: ""' in _settings(_service_block(e2e, "server"))
    assert "HIVEWISE_SLACK_SIGNING_SECRET" not in _service_block(e2e, "worker")
    assert "HIVEWISE_SLACK_SIGNING_SECRET=" in (COMPOSE / ".env.example").read_text().splitlines()


def test_no_compose_file_holds_a_secret() -> None:
    checked = 0
    for name in COMPOSE_FILES:
        for line in (COMPOSE / name).read_text().splitlines():
            match = _SECRET_LINE.match(line)
            if match is not None:
                checked += 1
                value = match.group(2).strip()
                interpolated = "${" in value and _LITERAL_DEFAULT.search(value) is None
                assert interpolated or value in ('""', "''"), match.group(1)
    assert checked > 0


def _port_mappings(text: str) -> list[str]:
    """Each entry of every `ports:` list, quotes removed. A flow-style list is refused."""
    lines = text.splitlines()
    found: list[str] = []
    for index, line in enumerate(lines):
        key = _PORTS_KEY.match(line)
        if key is None:
            continue
        assert key.group(2) == "", "ports is a block list"
        indent = len(key.group(1))
        for entry in lines[index + 1 :]:
            stripped = entry.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if len(entry) - len(entry.lstrip()) <= indent:
                break
            assert stripped.startswith("- "), stripped
            found.append(stripped[2:].strip().strip("\"'"))
    return found


def test_every_published_port_is_on_loopback() -> None:
    for name in COMPOSE_FILES:
        mappings = _port_mappings((COMPOSE / name).read_text())
        assert mappings, name
        for mapping in mappings:
            assert mapping.startswith("127.0.0.1:"), (name, mapping)
    e2e = _port_mappings((COMPOSE / "docker-compose.e2e.yml").read_text())
    assert e2e == ["127.0.0.1:9000:9000"]


def test_the_e2e_stack_takes_no_host_secret() -> None:
    text = (COMPOSE / "docker-compose.e2e.yml").read_text()
    for service in ["server", "worker"]:
        settings = _settings(_service_block(text, service))
        for name in E2E_BLANKED:
            assert f'{name}: ""' in settings, (service, name)


def test_the_meetings_folder_is_ignored() -> None:
    lines = (ROOT / ".gitignore").read_text().splitlines()
    assert "deploy/compose/meetings/" in lines
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        return
    # Ignored as git reads every ignore rule, none negating it later.
    result = subprocess.run(
        [git, "check-ignore", "-q", "--no-index", "deploy/compose/meetings/standup/notes.md"],
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0


def test_the_e2e_worker_reads_the_e2e_config() -> None:
    text = (COMPOSE / "docker-compose.e2e.yml").read_text()
    block = _service_block(text, "worker")
    assert 'volumes: ["./e2e/kb.toml:/config/kb.toml:ro"]' in block


def test_the_commented_example_is_a_valid_config() -> None:
    text = (COMPOSE / "kb.toml").read_text()
    lines, start, end = _example_lines(text)
    example = lines[start + 1 : end]
    assert example
    assert all(line.startswith("#") for line in example)

    config = _example_config()
    assert [source.connector for source in config.sources] == ["meetings", "slack"]
    assert [source.name for source in config.sources] == ["standup", "platform-chat"]
    assert [source.scope for source in config.sources] == ["team:platform"] * 2
    assert [source.every_minutes for source in config.sources] == [60, 60]
    assert config.sources[0].options == {"folder": "/data/meetings/standup"}
    assert config.sources[1].options == {"channel": "C0123456789", "backfill_days": "0"}
    assert config.worker.enabled is True
    assert config.notifier.transports == ["slack", "email"]
    assert config.notifier.email is not None
    assert config.notifier.email.security == "starttls"
    assert config.notifier.email.port == 587
    assert config.notifier.email.password_env == "HIVEWISE_SMTP_PASSWORD"
    assert config.slack is not None
    assert config.slack.app is True
    assert config.slack.signing_secret_env == "HIVEWISE_SLACK_SIGNING_SECRET"
    assert config.slack.channels == {"C0123456789": "team:platform"}
    # Turning the app on needs an https public_url, which the example says beside it.
    [app_line] = [line for line in example if line.startswith("# app = true")]
    assert "# needs an https [server] public_url and HIVEWISE_SLACK_SIGNING_SECRET" in app_line

    as_it_stands = Config.model_validate(tomllib.loads(text))
    assert as_it_stands.sources == []
    assert as_it_stands.notifier.transports == []
    assert as_it_stands.worker.enabled is False


def test_the_example_sources_build_their_connectors(monkeypatch: pytest.MonkeyPatch) -> None:
    # The worker's own builders accept each example source's options; none makes a call.
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", "xoxb-synthetic-example")
    config = _example_config()
    built = build_connectors(config.sources, slack=config.slack)
    assert sorted(built) == ["platform-chat", "standup"]


def test_the_env_example_names_the_new_variables_empty() -> None:
    lines = (COMPOSE / ".env.example").read_text().splitlines()
    assert "HIVEWISE_SLACK_BOT_TOKEN=" in lines
    assert "HIVEWISE_SMTP_PASSWORD=" in lines


@pytest.mark.parametrize("service", ["server", "worker"])
def test_the_services_run_as_the_chart_pods_do(service: str) -> None:
    # The chart's container security context, in Compose: a read-only root with /tmp the one
    # writable place, no capability and no privilege escalation. The compose-e2e job runs the
    # real image this way.
    block = _settings(_service_block((COMPOSE / "docker-compose.yml").read_text(), service))
    assert "read_only: true" in block
    assert "- no-new-privileges:true" in block
    assert block[block.index("cap_drop:") + 1] == "- ALL"
    assert block[block.index("tmpfs:") + 1] == "- /tmp"


def test_the_e2e_config_enables_the_worker() -> None:
    config = tomllib.loads((COMPOSE / "e2e" / "kb.toml").read_text())
    assert config["worker"] == {"enabled": True}
