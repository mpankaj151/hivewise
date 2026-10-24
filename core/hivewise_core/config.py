"""kb.toml: the one config file for a Hivewise installation."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hivewise_core.errors import ConfigError
from hivewise_core.models import Embedder, FakeEmbedder, OpenAICompatibleEmbedder

CONFIG_FILENAME = "kb.toml"


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StoreConfig(_Section):
    adapter: Literal["sqlite"] = "sqlite"
    path: str = "kb.sqlite"


class EmbedConfig(_Section):
    provider: Literal["fake", "openai"] = "fake"
    model: str = "fake-hash-v1"
    dimension: int = Field(default=64, ge=2)
    base_url: str = "http://localhost:11434/v1"
    api_key_env: str = "HIVEWISE_EMBED_API_KEY"


class ModelsConfig(_Section):
    embed: EmbedConfig = Field(default_factory=EmbedConfig)


class SoloConfig(_Section):
    person_id: str = "solo"
    display_name: str = "Me"
    harvester_id: str = "kb-cli"
    scope: str = "person:solo"


class Config(_Section):
    store: StoreConfig = Field(default_factory=StoreConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    solo: SoloConfig = Field(default_factory=SoloConfig)


def default_config_toml() -> str:
    return (
        "# Hivewise configuration. See docs/superpowers/specs for what each role does.\n"
        "[store]\n"
        'adapter = "sqlite"\n'
        'path = "kb.sqlite"\n'
        "\n"
        "[models.embed]\n"
        '# "fake" is offline and deterministic. "openai" works with any OpenAI-compatible\n'
        "# endpoint, including Ollama (http://localhost:11434/v1) and vLLM.\n"
        'provider = "fake"\n'
        'model = "fake-hash-v1"\n'
        "dimension = 64\n"
        'base_url = "http://localhost:11434/v1"\n'
        'api_key_env = "HIVEWISE_EMBED_API_KEY"\n'
        "\n"
        "[solo]\n"
        'person_id = "solo"\n'
        'display_name = "Me"\n'
        'harvester_id = "kb-cli"\n'
        'scope = "person:solo"\n'
    )


def load_config(directory: Path) -> Config:
    path = directory / CONFIG_FILENAME
    if not path.exists():
        raise ConfigError(f"{path} not found; run `kb init` first")
    try:
        data = tomllib.loads(path.read_text())
        return Config.model_validate(data)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    except ValidationError as exc:
        # Never echo input values: a misplaced API key would end up in logs and terminals.
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors(include_input=False)
        )
        raise ConfigError(f"{path}: {problems}") from exc


def build_embedder(config: EmbedConfig) -> Embedder:
    if config.provider == "fake":
        return FakeEmbedder(dimension=config.dimension)
    return OpenAICompatibleEmbedder(
        base_url=config.base_url,
        model=config.model,
        dimension=config.dimension,
        api_key=os.environ.get(config.api_key_env),
    )
