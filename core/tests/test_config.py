import tomllib
from pathlib import Path
from typing import Any

import pytest

from hivewise_core import config as config_module
from hivewise_core.config import (
    CONFIG_FILENAME,
    Config,
    HarvestConfig,
    PrivacyConfig,
    RoleConfig,
    build_completer,
    build_embedder,
    default_config_toml,
    load_config,
)
from hivewise_core.errors import ConfigError
from hivewise_core.models import (
    FakeEmbedder,
    OfflineCompleter,
    OpenAICompatibleCompleter,
    OpenAICompatibleEmbedder,
)


def test_default_config_round_trips(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml())
    cfg = load_config(tmp_path)
    assert cfg.store.adapter == "sqlite" and cfg.store.path == "kb.sqlite"
    assert cfg.models.embed.provider == "fake" and cfg.models.embed.dimension == 64
    assert cfg.solo.person_id == "solo" and cfg.solo.scope == "person:solo"
    budgets = cfg.harvest.budget_tokens
    assert (budgets.extract, budgets.redact, budgets.screen) == (200_000, 50_000, 200_000)


def test_missing_and_malformed_config_raise(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path)
    (tmp_path / CONFIG_FILENAME).write_text("[models.embed]\nprovider = 'carrier-pigeon'\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path)
    (tmp_path / CONFIG_FILENAME).write_text("this is not toml = = =")
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_build_embedder_by_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = build_embedder(Config().models.embed)
    assert isinstance(fake, FakeEmbedder) and fake.dimension == 64
    monkeypatch.setenv("HIVEWISE_EMBED_API_KEY", "secret")
    cfg = Config.model_validate(
        {"models": {"embed": {"provider": "openai", "model": "nomic-embed-text", "dimension": 768}}}
    )
    live = build_embedder(cfg.models.embed)
    assert (
        isinstance(live, OpenAICompatibleEmbedder)
        and live.model_id == "nomic-embed-text"
        and live.dimension == 768
    )


def test_config_errors_never_echo_input_values(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text('[models.embed]\napi_key = "sk-proj-SECRET"\n')
    with pytest.raises(ConfigError) as info:
        load_config(tmp_path)
    assert "SECRET" not in str(info.value)


def test_default_config_has_every_role_and_harvest_section() -> None:
    cfg = Config()
    for role in (cfg.models.extract, cfg.models.redact, cfg.models.screen):
        assert role.model_dump() == {
            "provider": "fake",
            "model": "offline-rules-v1",
            "base_url": "http://localhost:11434/v1",
            "api_key_env": "HIVEWISE_MODEL_API_KEY",
            "max_output_tokens": 2048,
        }
    harvest = cfg.harvest
    assert (harvest.chunk_chars, harvest.low_confidence, harvest.review_expiry_days) == (
        6000,
        0.5,
        14,
    )
    assert harvest.budget_tokens.model_dump() == {
        "extract": 200_000,
        "redact": 50_000,
        # Screen reads every chunk, as extract does, so it gets the same allowance (R40).
        "screen": 200_000,
    }
    assert harvest.sessions.model_dump() == {
        "enabled": True,
        "claude_projects_dir": "~/.claude/projects",
        "codex_sessions_dir": "~/.codex/sessions",
        "session_browser_dir": "~/.session-browser",
        "settle_hours": 2,
        "facet_grace_hours": 48,
    }
    assert harvest.memory.model_dump() == {
        "enabled": True,
        "roots": ["~/.claude/projects/*/memory"],
    }
    assert cfg.privacy.blocklist == []


def test_m1_config_without_harvest_or_privacy_sections_still_loads(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        '[store]\npath = "kb.sqlite"\n\n[models.embed]\nprovider = "fake"\n\n'
        '[solo]\nperson_id = "solo"\n'
    )
    cfg = load_config(tmp_path)
    assert cfg.models.extract == cfg.models.redact == cfg.models.screen == RoleConfig()
    assert cfg.harvest == HarvestConfig() and cfg.privacy == PrivacyConfig()


def test_harvest_defaults_are_overridable_and_bounded(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        "[harvest]\nchunk_chars = 8000\nlow_confidence = 0.7\n\n"
        "[harvest.budget_tokens]\nextract = 1000\n\n"
        "[harvest.sessions]\nsettle_hours = 0\n\n"
        '[privacy]\nblocklist = ["Priya"]\n'
    )
    cfg = load_config(tmp_path)
    assert (cfg.harvest.chunk_chars, cfg.harvest.low_confidence) == (8000, 0.7)
    assert cfg.harvest.budget_tokens.extract == 1000 and cfg.harvest.budget_tokens.screen == 200_000
    assert cfg.harvest.sessions.settle_hours == 0 and cfg.privacy.blocklist == ["Priya"]
    for bad in (
        "[harvest]\nchunk_chars = 100\n",
        "[harvest]\nlow_confidence = 1.5\n",
        "[harvest]\nreview_expiry_days = 0\n",
        "[harvest.sessions]\nfacet_grace_hours = -1\n",
        "[harvest.budget_tokens]\nscreen = -1\n",
        "[models.extract]\nmax_output_tokens = 10\n",
        "[models.screen]\nprovider = 'carrier-pigeon'\n",
        "[privacy]\nallowlist = []\n",
    ):
        (tmp_path / CONFIG_FILENAME).write_text(bad)
        with pytest.raises(ConfigError):
            load_config(tmp_path)


def test_build_completer_fake_and_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    assert isinstance(build_completer(Config().models.extract), OfflineCompleter)
    monkeypatch.delenv("HIVEWISE_MODEL_API_KEY", raising=False)
    cfg = Config.model_validate(
        {"models": {"screen": {"provider": "openai", "model": "qwen2.5:7b"}}}
    )
    live = build_completer(cfg.models.screen)
    assert isinstance(live, OpenAICompatibleCompleter) and live.model_id == "qwen2.5:7b"

    seen: dict[str, Any] = {}

    def record(**kwargs: Any) -> OfflineCompleter:
        seen.update(kwargs)
        return OfflineCompleter()

    monkeypatch.setattr(config_module, "OpenAICompatibleCompleter", record)
    monkeypatch.setenv("TEAM_LLM_KEY", "k-from-env")
    role = RoleConfig(
        provider="openai",
        model="m",
        base_url="http://llm.local/v1",
        api_key_env="TEAM_LLM_KEY",
        max_output_tokens=256,
    )
    build_completer(role)
    assert seen == {
        "base_url": "http://llm.local/v1",
        "model": "m",
        "api_key": "k-from-env",
        "max_output_tokens": 256,
    }


def test_default_config_toml_parses_to_defaults() -> None:
    # Every setting is written out, each holding its default, so kb.toml documents them all.
    assert tomllib.loads(default_config_toml()) == Config().model_dump()
