from pathlib import Path

import pytest

from hivewise_core.config import (
    CONFIG_FILENAME,
    Config,
    build_embedder,
    default_config_toml,
    load_config,
)
from hivewise_core.errors import ConfigError
from hivewise_core.models import FakeEmbedder, OpenAICompatibleEmbedder


def test_default_config_round_trips(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml())
    cfg = load_config(tmp_path)
    assert cfg.store.adapter == "sqlite" and cfg.store.path == "kb.sqlite"
    assert cfg.models.embed.provider == "fake" and cfg.models.embed.dimension == 64
    assert cfg.solo.person_id == "solo" and cfg.solo.scope == "person:solo"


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
