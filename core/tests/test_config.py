import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from hivewise_core import config as config_module
from hivewise_core.classify import ClassifyRole
from hivewise_core.config import (
    CONFIG_FILENAME,
    Config,
    FallbackConfig,
    HarvestConfig,
    IngestSettings,
    PrivacyConfig,
    RoleConfig,
    SlackConfig,
    StoreConfig,
    build_answerer,
    build_classifier,
    build_completer,
    build_embedder,
    build_roles,
    default_config_toml,
    load_config,
)
from hivewise_core.errors import ConfigError
from hivewise_core.models import (
    AnthropicCompleter,
    FakeEmbedder,
    OfflineCompleter,
    OpenAICompatibleCompleter,
    OpenAICompatibleEmbedder,
)
from hivewise_core.trust import DEFAULT_SOURCE_AUTHORITY

ALL_CLIS = ("claude", "codex", "copilot", "opencode")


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
    models = cfg.models
    for role in (models.extract, models.redact, models.screen, models.classify, models.answer):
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
        "classify": 200_000,
    }
    assert cfg.ingest.model_dump() == {
        "shortlist_k": 10,
        "contested_threshold": 3,
        "source_authority": DEFAULT_SOURCE_AUTHORITY,
    }
    assert harvest.sessions.model_dump() == {
        "enabled": True,
        "clis": ["claude", "codex"],  # an M2a kb.toml has no clis: it keeps its two (D11)
        "claude_projects_dir": "~/.claude/projects",
        "codex_sessions_dir": "~/.codex/sessions",
        "copilot_state_dir": "~/.copilot/session-state",
        "opencode_db": "~/.local/share/opencode/opencode.db",
        "session_browser_dir": "~/.session-browser",
        "settle_hours": 2,
        "facet_grace_hours": 48,
    }
    assert harvest.memory.model_dump() == {
        "enabled": True,
        "roots": ["~/.claude/projects/*/memory"],
    }
    assert cfg.privacy.blocklist == []
    # Solo mode: no team server to push to, and no server of its own.
    assert cfg.team.server_url is None and cfg.server is None and cfg.oidc is None


def test_server_and_oidc_sections_hold_their_defaults(tmp_path: Path) -> None:
    # A server's kb.toml is written by hand: only the URLs and the client id are required.
    (tmp_path / CONFIG_FILENAME).write_text(
        '[server]\npublic_url = "https://kb.test"\n\n'
        '[oidc]\nissuer = "https://issuer.test"\nclient_id = "hivewise-test"\n'
    )
    cfg = load_config(tmp_path)
    assert cfg.server is not None and cfg.server.model_dump() == {
        "public_url": "https://kb.test",
        "host": "127.0.0.1",
        "port": 8787,
        "session_secret_env": "HIVEWISE_SESSION_SECRET",
        "session_hours": 12,
        "obo_minutes": 60,
        "admin_emails": [],
    }
    assert cfg.oidc is not None and cfg.oidc.model_dump() == {
        "issuer": "https://issuer.test",
        "client_id": "hivewise-test",
        "client_secret_env": "HIVEWISE_OIDC_CLIENT_SECRET",
        "scopes": ["openid", "email", "profile"],
        "audience": None,
        "algorithms": ["RS256", "ES256"],
    }
    for bad in (
        '[server]\nhost = "0.0.0.0"\n',  # no public_url
        '[server]\npublic_url = "https://kb.test"\nport = 0\n',
        '[server]\npublic_url = "https://kb.test"\nport = 65536\n',
        '[server]\npublic_url = "https://kb.test"\nsession_hours = 0\n',
        '[server]\npublic_url = "https://kb.test"\nobo_minutes = 0\n',
        '[oidc]\nissuer = "https://issuer.test"\n',  # no client_id
        '[oidc]\nissuer = "https://issuer.test"\nclient_id = "c"\nclient_secret = "s"\n',
        '[team]\nserver = "https://kb.test"\n',
    ):
        (tmp_path / CONFIG_FILENAME).write_text(bad)
        with pytest.raises(ConfigError):
            load_config(tmp_path)


def test_team_server_url_is_set_by_replacing_the_commented_line(tmp_path: Path) -> None:
    # Later fixtures set [team] server_url this way; a second [team] table would not parse.
    text = default_config_toml()
    assert text.count("[team]\n") == 1
    (tmp_path / CONFIG_FILENAME).write_text(
        text.replace('# server_url = "https://kb.example.com"', 'server_url = "https://kb.test"')
    )
    assert load_config(tmp_path).team.server_url == "https://kb.test"
    (tmp_path / CONFIG_FILENAME).write_text(text + '\n[team]\nserver_url = "https://kb.test"\n')
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_config_has_the_copilot_and_opencode_paths(tmp_path: Path) -> None:
    text = default_config_toml()
    assert 'copilot_state_dir = "~/.copilot/session-state"' in text
    assert 'opencode_db = "~/.local/share/opencode/opencode.db"' in text
    sessions = Config.model_validate(tomllib.loads(text)).harvest.sessions
    # The template opts a new install in to every CLI; the default keeps an M2a kb.toml's.
    assert sessions == Config().harvest.sessions.model_copy(update={"clis": list(ALL_CLIS)})
    assert (sessions.copilot_state_dir, sessions.opencode_db) == (
        "~/.copilot/session-state",
        "~/.local/share/opencode/opencode.db",
    )

    (tmp_path / CONFIG_FILENAME).write_text(
        '[harvest.sessions]\ncopilot_state_dir = "/c/state"\nopencode_db = "/o/opencode.db"\n'
    )
    overridden = load_config(tmp_path).harvest.sessions
    assert (overridden.copilot_state_dir, overridden.opencode_db) == ("/c/state", "/o/opencode.db")


def test_m1_config_without_harvest_or_privacy_sections_still_loads(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        '[store]\npath = "kb.sqlite"\n\n[models.embed]\nprovider = "fake"\n\n'
        '[solo]\nperson_id = "solo"\n'
    )
    cfg = load_config(tmp_path)
    models = cfg.models
    assert models.extract == models.redact == models.screen == RoleConfig()
    assert models.classify == models.answer == RoleConfig()
    assert cfg.harvest == HarvestConfig() and cfg.privacy == PrivacyConfig()
    assert cfg.ingest == IngestSettings()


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
        "[harvest.budget_tokens]\nclassify = -1\n",
        "[ingest]\nshortlist_k = 0\n",
        "[ingest]\ncontested_threshold = 0\n",
        "[ingest]\nthreshold = 0.8\n",
        "[models.extract]\nmax_output_tokens = 10\n",
        "[models.screen]\nprovider = 'carrier-pigeon'\n",
        "[models.answer]\nprovider = 'carrier-pigeon'\n",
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


def test_an_anthropic_role_defaults_to_the_anthropic_api(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        '[models.classify]\nprovider = "anthropic"\nmodel = "claude-opus-5-5"\n'
    )
    role = load_config(tmp_path).models.classify
    assert role.provider == "anthropic" and role.base_url == "https://api.anthropic.com"
    assert role.api_key_env == "HIVEWISE_MODEL_API_KEY"
    # Another provider keeps its own default.
    assert RoleConfig(provider="openai").base_url == "http://localhost:11434/v1"


def test_an_anthropic_role_keeps_an_explicit_base_url(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        '[models.classify]\nprovider = "anthropic"\nmodel = "claude-opus-5-5"\n'
        'base_url = "https://gateway.example.com/anthropic"\n'
    )
    role = load_config(tmp_path).models.classify
    assert role.base_url == "https://gateway.example.com/anthropic"
    # The OpenAI-compatible default is never an Anthropic base, written out or not: posting
    # the key there would send it over plain HTTP to whatever listens on the port.
    written = RoleConfig(provider="anthropic", base_url="http://localhost:11434/v1")
    assert written.base_url == "https://api.anthropic.com"
    # Another provider keeps it as given.
    assert RoleConfig(provider="openai", base_url="http://localhost:11434/v1").base_url == (
        "http://localhost:11434/v1"
    )


def test_a_kb_init_role_switched_to_anthropic_talks_to_the_anthropic_api(
    tmp_path: Path,
) -> None:
    # kb init writes base_url into every role; switching only the provider is enough.
    old = (
        "[models.classify]\n"
        "# Labels an approved item against each similar item already kept.\n"
        'provider = "fake"'
    )
    text = default_config_toml()
    assert old in text
    (tmp_path / CONFIG_FILENAME).write_text(text.replace(old, old.replace('"fake"', '"anthropic"')))
    models = load_config(tmp_path).models
    assert models.classify.provider == "anthropic"
    assert models.classify.base_url == "https://api.anthropic.com"
    assert models.extract.base_url == "http://localhost:11434/v1"


def test_build_completer_anthropic_reads_the_key_from_the_named_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "sk-ant-test-0000"
    monkeypatch.setenv("TEAM_CLAUDE_KEY", key)
    role = RoleConfig(
        provider="anthropic",
        model="claude-opus-5-5",
        api_key_env="TEAM_CLAUDE_KEY",
        max_output_tokens=16000,
    )
    live = build_completer(role)
    assert isinstance(live, AnthropicCompleter) and live.model_id == "claude-opus-5-5"
    assert live.max_output_tokens == 16000
    leaked = key in repr(live)
    assert not leaked

    seen: dict[str, Any] = {}

    def record(**kwargs: Any) -> OfflineCompleter:
        seen.update(kwargs)
        return OfflineCompleter()

    monkeypatch.setattr(config_module, "AnthropicCompleter", record)
    build_completer(role)
    assert seen == {
        "base_url": "https://api.anthropic.com",
        "model": "claude-opus-5-5",
        "api_key": key,
        "max_output_tokens": 16000,
    }


def test_anthropic_is_no_embed_provider(tmp_path: Path) -> None:
    # Anthropic has no embeddings endpoint.
    (tmp_path / CONFIG_FILENAME).write_text('[models.embed]\nprovider = "anthropic"\n')
    with pytest.raises(ConfigError, match=r"models\.embed\.provider: "):
        load_config(tmp_path)


def test_default_config_toml_parses_to_defaults() -> None:
    # Every setting is written out, each holding its default, so kb.toml documents them all;
    # but clis, whose default keeps an M2a kb.toml's two CLIs, while a new install gets all.
    # A setting whose default is None is left out of both: [team] holds only its commented
    # server_url, and [server] and [oidc] are written by hand on a server, never by kb init.
    written = tomllib.loads(default_config_toml())
    assert written["harvest"]["sessions"].pop("clis") == list(ALL_CLIS)
    defaults = Config().model_dump(exclude_none=True)
    assert defaults["harvest"]["sessions"].pop("clis") == ["claude", "codex"]
    assert written["store"]["dsn_env"] == "HIVEWISE_PG_DSN"
    assert written["team"] == {}
    # [[sources]], [worker] and [notifier] are a server's settings, written by hand.
    for section in ("sources", "worker", "notifier"):
        defaults.pop(section)
    for section in ("server", "oidc", "sources", "worker", "notifier"):
        assert section not in written
    for section in ("server", "oidc", "slack"):
        assert section not in written
        assert section not in defaults
    assert written == defaults


def test_session_clis_are_opt_in_and_a_new_install_gets_all_four(tmp_path: Path) -> None:
    # Each source is opt-in (D11): an M2a kb.toml, which has no clis, keeps its two CLIs.
    (tmp_path / CONFIG_FILENAME).write_text(
        '[harvest.sessions]\nclaude_projects_dir = "~/.claude/projects"\nsettle_hours = 2\n'
    )
    assert load_config(tmp_path).harvest.sessions.clis == ["claude", "codex"]
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml())
    assert load_config(tmp_path).harvest.sessions.clis == list(ALL_CLIS)
    (tmp_path / CONFIG_FILENAME).write_text('[harvest.sessions]\nclis = ["claude", "cursor"]\n')
    with pytest.raises(ConfigError, match=r"harvest\.sessions\.clis\.1: ") as info:
        load_config(tmp_path)
    assert "cursor" not in str(info.value)


def test_new_roles_budget_and_shortlist_k_default() -> None:
    c = Config()
    assert c.models.classify.provider == "fake" and c.models.answer.provider == "fake"
    assert c.harvest.budget_tokens.classify == 200_000 and c.ingest.shortlist_k == 10


def test_default_toml_round_trips_the_new_sections() -> None:
    text = default_config_toml()
    for section in ("[models.classify]", "[models.answer]", "[ingest]"):
        assert f"\n{section}\n" in text
    cfg = Config.model_validate(tomllib.loads(text))
    assert cfg.models.classify == cfg.models.answer == RoleConfig()
    assert cfg.harvest.budget_tokens.classify == 200_000 and cfg.ingest.shortlist_k == 10


def test_new_sections_are_overridable(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        '[models.classify]\nprovider = "openai"\nmodel = "qwen2.5:7b"\n\n'
        "[harvest.budget_tokens]\nclassify = 1234\n\n"
        "[ingest]\nshortlist_k = 3\n"
    )
    cfg = load_config(tmp_path)
    assert (cfg.models.classify.provider, cfg.models.classify.model) == ("openai", "qwen2.5:7b")
    assert cfg.harvest.budget_tokens.classify == 1234 and cfg.ingest.shortlist_k == 3


def test_a_partial_source_authority_table_keeps_the_other_defaults(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text("[ingest.source_authority]\nslack = 0.3\n")
    cfg = load_config(tmp_path)
    assert cfg.ingest.source_authority == {**DEFAULT_SOURCE_AUTHORITY, "slack": 0.3}
    # A type no default names is kept beside them.
    (tmp_path / CONFIG_FILENAME).write_text("[ingest.source_authority]\nwiki = 0.8\n")
    assert load_config(tmp_path).ingest.source_authority == {
        **DEFAULT_SOURCE_AUTHORITY,
        "wiki": 0.8,
    }


@pytest.mark.parametrize("value", ["7", "-0.1", "1.01", "nan"])
def test_a_source_authority_value_outside_zero_to_one_is_a_config_error(
    tmp_path: Path, value: str
) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(f"[ingest.source_authority]\nmeeting = {value}\n")
    with pytest.raises(ConfigError, match=r"ingest\.source_authority: ") as info:
        load_config(tmp_path)
    assert str(tmp_path / CONFIG_FILENAME) in str(info.value)
    assert value not in str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
    # The edges hold.
    for edge in ("0", "1"):
        (tmp_path / CONFIG_FILENAME).write_text(f"[ingest.source_authority]\nmeeting = {edge}\n")
        assert load_config(tmp_path).ingest.source_authority["meeting"] == float(edge)


def test_build_classifier_caps_only_a_live_role(monkeypatch: pytest.MonkeyPatch) -> None:
    offline = build_classifier(Config())
    assert isinstance(offline, ClassifyRole) and isinstance(offline.completer, OfflineCompleter)
    # The offline rules cost nothing, so a fake role is never capped; spend is still counted.
    assert (offline.budget.role, offline.budget.limit) == ("classify", None)
    assert offline.budget.spent == 0
    monkeypatch.delenv("HIVEWISE_MODEL_API_KEY", raising=False)
    cfg = Config.model_validate(
        {
            "models": {"classify": {"provider": "openai", "model": "qwen2.5:7b"}},
            "harvest": {"budget_tokens": {"classify": 1234}},
        }
    )
    live = build_classifier(cfg)
    assert isinstance(live.completer, OpenAICompatibleCompleter)
    assert live.completer.model_id == "qwen2.5:7b"
    assert (live.budget.role, live.budget.limit) == ("classify", 1234)
    # Each call builds a fresh budget.
    assert build_classifier(cfg).budget is not live.budget


def test_build_answerer_by_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    assert isinstance(build_answerer(Config()), OfflineCompleter)
    monkeypatch.delenv("HIVEWISE_MODEL_API_KEY", raising=False)
    cfg = Config.model_validate({"models": {"answer": {"provider": "openai", "model": "llama3"}}})
    live = build_answerer(cfg)
    assert isinstance(live, OpenAICompatibleCompleter) and live.model_id == "llama3"


def test_store_app_role_defaults_and_refuses_unsafe_names(tmp_path: Path) -> None:
    # One Postgres role per deployment on a shared cluster. The name reaches SQL only as an
    # identifier, and a pg_ name belongs to the server's own roles.
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml())
    assert load_config(tmp_path).store.app_role == "hivewise_app"
    assert tomllib.loads(default_config_toml())["store"]["app_role"] == "hivewise_app"
    (tmp_path / CONFIG_FILENAME).write_text('[store]\napp_role = "hw_kb_a"\n')
    assert load_config(tmp_path).store.app_role == "hw_kb_a"
    for bad in ("pg_admin", "Robert'); drop", "a" * 64, ""):
        (tmp_path / CONFIG_FILENAME).write_text(f"[store]\napp_role = {bad!r}\n")
        with pytest.raises(ConfigError, match=r"store\.app_role: ") as info:
            load_config(tmp_path)
        # The message never echoes the value.
        message = str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
        assert not bad or bad not in message, bad


def test_the_store_names_its_secret_variable(tmp_path: Path) -> None:
    # kb import --restore reads the KB secret only from the variable [store] secret_env names.
    assert Config().store.secret_env == "HIVEWISE_KB_SECRET"
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml())
    assert load_config(tmp_path).store.secret_env == "HIVEWISE_KB_SECRET"
    (tmp_path / CONFIG_FILENAME).write_text('[store]\nsecret_env = "TEAM_KB_SECRET"\n')
    assert load_config(tmp_path).store.secret_env == "TEAM_KB_SECRET"


def test_git_is_a_store_adapter(tmp_path: Path) -> None:
    # kb init --adapter git writes the git store's kb.toml: its two [store] lines differ.
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml("git"))
    store = load_config(tmp_path).store
    assert (store.adapter, store.path) == ("git", "kb-store")
    sqlite_lines = default_config_toml().splitlines(keepends=True)
    git_lines = default_config_toml("git").splitlines(keepends=True)
    assert len(git_lines) == len(sqlite_lines)
    changed = [(a, b) for a, b in zip(sqlite_lines, git_lines, strict=True) if a != b]
    assert changed == [
        ('adapter = "sqlite"\n', 'adapter = "git"\n'),
        ('path = "kb.sqlite"\n', 'path = "kb-store"\n'),
    ]
    assert default_config_toml("sqlite") == default_config_toml()
    # Another adapter is refused, naming the option and never the value.
    (tmp_path / CONFIG_FILENAME).write_text('[store]\nadapter = "hg"\n')
    present = "hg" in (tmp_path / CONFIG_FILENAME).read_text()
    assert present  # the positive control: the value is in the kb.toml being loaded
    with pytest.raises(ConfigError, match=r"store\.adapter: ") as info:
        load_config(tmp_path)
    message = str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
    named = "hg" in message
    assert not named


def _git_store_with_remote(directory: Path, remote: str) -> str:
    """Write a kb.toml naming the git adapter and `remote`; the text written."""
    # A JSON string is a TOML basic string: it escapes the quote and the line break.
    text = f'[store]\nadapter = "git"\nremote = {json.dumps(remote)}\n'
    (directory / CONFIG_FILENAME).write_text(text)
    return text


def test_a_remote_is_a_path_never_a_url(tmp_path: Path) -> None:
    # A git remote is a directory: absolute, or relative to the kb directory. A space or a
    # quote in it is a path like any other.
    for good in ("/srv/kb-remote", "../kb-remote", 'remote dir/it\'s "here"'):
        _git_store_with_remote(tmp_path, good)
        assert load_config(tmp_path).store.remote == good
    # A URL, an scp-style host:path, a blank value or a second line is refused with a fixed
    # phrase that never names the value.
    for bad in (
        "https://example.invalid/kb.git",
        "ssh://example.invalid/kb",
        "file:///srv/kb",
        "example.invalid:kb",
        "git@example.invalid:kb.git",
        # Its `://` follows a `/`, so only the `://` rule refuses it: no `:` before the `/`.
        "srv/https://example.invalid/kb.git",
        "",
        " ",
        "a\nb",
    ):
        text = _git_store_with_remote(tmp_path, bad)
        assert tomllib.loads(text)["store"]["remote"] == bad  # the positive control
        with pytest.raises(ConfigError) as info:
            load_config(tmp_path)
        error = str(info.value)
        # The leak boolean first, before any other assertion on the message.
        if "example.invalid" in bad:
            leaked = "example.invalid" in error
        else:
            message = error.removeprefix(str(tmp_path / CONFIG_FILENAME))
            leaked = bool(bad.strip()) and bad in message
        assert not leaked, bad
        assert "[store] remote is a directory, never a URL" in error, bad


@pytest.mark.parametrize(
    "remote", ["/srv/kb\x00", "/srv/kb\n", "/srv/kb\r", "/srv/\x1bkb", "/srv/kb\tx", "/srv/kb\x7f"]
)
def test_a_remote_with_a_control_character_is_refused(tmp_path: Path, remote: str) -> None:
    # Through load_config, whose ConfigError is built with errors(include_input=False); the
    # control character is written as a TOML escape (json.dumps), never raw.
    text = _git_store_with_remote(tmp_path, remote)
    assert tomllib.loads(text)["store"]["remote"] == remote  # the positive control
    # The probe is in every case's value (in "/srv/\x1bkb" too, which "/srv/kb" is not), so a
    # message that quoted the value would hold it.
    probe = "/srv/"
    assert probe in remote
    with pytest.raises(ConfigError) as info:
        load_config(tmp_path)
    message = str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
    leaked = probe in message
    assert not leaked
    assert "[store] remote is a directory, never a URL" in message


def test_a_remote_needs_the_git_adapter(tmp_path: Path) -> None:
    for adapter in ("sqlite", "postgres"):
        with pytest.raises(ValidationError, match=r'\[store\] remote needs adapter = "git"'):
            StoreConfig(adapter=adapter, remote="/srv/x")
    # With no remote every adapter loads as before.
    assert StoreConfig().remote is None
    for adapter in ("sqlite", "postgres", "git"):
        assert StoreConfig(adapter=adapter).remote is None
        (tmp_path / CONFIG_FILENAME).write_text(f'[store]\nadapter = "{adapter}"\n')
        store = load_config(tmp_path).store
        assert (store.adapter, store.remote) == (adapter, None)


def test_init_writes_the_remote_as_a_toml_string(tmp_path: Path) -> None:
    # The value comes back as given: a space, a quote and a backslash are escaped, never
    # written raw. A control character is refused, as the test above pins.
    for remote in ('/srv/a dir/it\'s "here"', "/srv/back\\slash"):
        (tmp_path / CONFIG_FILENAME).write_text(default_config_toml("git", remote=remote))
        store = load_config(tmp_path).store
        assert (store.adapter, store.remote) == ("git", remote)
    text = default_config_toml("git")
    assert not any(line.startswith("remote") for line in text.splitlines())
    assert load_config_text(tmp_path, text).store.remote is None


def load_config_text(directory: Path, text: str) -> Config:
    """`text` as the kb.toml in `directory`, loaded."""
    (directory / CONFIG_FILENAME).write_text(text)
    return load_config(directory)


def test_questions_settings_default_and_validate(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml())
    cfg = load_config(tmp_path)
    assert (cfg.questions.escalate_days, cfg.questions.auto_close_confidence) == (3, None)
    assert cfg.team.default_scope is None
    assert cfg.questions == Config().questions
    text = default_config_toml()
    # [questions] comes before [privacy]; default_scope is a commented line under [team].
    assert text.index("\n[questions]\nescalate_days = 3  # ") < text.index("\n[privacy]\n")
    assert "\n# auto_close_confidence = 0.9  # " in text
    team = text[text.index("\n[team]\n") :]
    assert '\n# default_scope = "team:platform"  # ' in team

    for bad, field in (
        ("[questions]\nescalate_days = 0\n", r"questions\.escalate_days: "),
        ("[questions]\nauto_close_confidence = 1.5\n", r"questions\.auto_close_confidence: "),
        ("[questions]\nauto_close_confidence = -0.1\n", r"questions\.auto_close_confidence: "),
        ("[questions]\nescalate_after = 3\n", r"questions\.escalate_after: "),
    ):
        (tmp_path / CONFIG_FILENAME).write_text(bad)
        with pytest.raises(ConfigError, match=field):
            load_config(tmp_path)
    for bad in ("platform", "team:", "group:platform"):
        (tmp_path / CONFIG_FILENAME).write_text(f'[team]\ndefault_scope = "{bad}"\n')
        with pytest.raises(ConfigError, match=r"team\.default_scope: ") as info:
            load_config(tmp_path)
        message = str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
        assert "default_scope is not a scope" in message
        # The message never echoes the value.
        assert bad not in message, bad

    (tmp_path / CONFIG_FILENAME).write_text(
        '[team]\ndefault_scope = "team:platform"\n\n'
        "[questions]\nescalate_days = 5\nauto_close_confidence = 0.9\n"
    )
    cfg = load_config(tmp_path)
    assert cfg.team.default_scope == "team:platform"
    assert (cfg.questions.escalate_days, cfg.questions.auto_close_confidence) == (5, 0.9)
    # The commented line, uncommented, sets it, as server_url is set.
    (tmp_path / CONFIG_FILENAME).write_text(
        text.replace('# default_scope = "team:platform"', 'default_scope = "team:platform"')
    )
    assert load_config(tmp_path).team.default_scope == "team:platform"


SOURCE_TOML = (
    '[[sources]]\nname = "standup"\nconnector = "fake"\nscope = "team:platform"\nowner = "p1"\n'
    'delegate = "p3"\n[sources.options]\nfolder = "standups"\n'
)


def test_sources_worker_and_notifier_settings_load_and_validate(tmp_path: Path) -> None:
    # A default kb.toml has no sources and the default worker and notifier settings.
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml())
    config = load_config(tmp_path)
    assert config.sources == []
    assert config.worker.enabled is False and config.worker.batch_documents == 5
    assert config.worker.tick_seconds == 30
    assert config.notifier.max_per_recipient == 5 and config.notifier.window_hours == 24
    assert config.notifier.retry_minutes == 5 and config.notifier.max_attempts == 8
    (tmp_path / CONFIG_FILENAME).write_text("[worker]\nbatch_documents = 51\n")
    with pytest.raises(ConfigError, match=r"worker\.batch_documents: ") as info:
        load_config(tmp_path)
    assert "51" not in str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))

    # A [[sources]] table, written by hand on a server.
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml() + "\n" + SOURCE_TOML)
    [source] = load_config(tmp_path).sources
    assert (source.name, source.connector, source.scope) == ("standup", "fake", "team:platform")
    assert (source.owner, source.delegate) == ("p1", "p3")
    assert source.every_minutes == 60 and source.excerpts is True
    assert source.options == {"folder": "standups"}

    # Each refusal names the field and never the value.
    for old, new, field, value in (
        ('scope = "team:platform"', 'scope = "person:p1"', "scope", "person:p1"),
        ('scope = "team:platform"', 'scope = "platform"', "scope", "platform"),
        ('name = "standup"', 'name = "Stand Up"', "name", "Stand Up"),
        ('owner = "p1"', 'owner = "p1"\nevery_minutes = 1', "every_minutes", "1"),
    ):
        (tmp_path / CONFIG_FILENAME).write_text(SOURCE_TOML.replace(old, new))
        with pytest.raises(ConfigError, match=rf"sources\.0\.{field}: ") as info:
            load_config(tmp_path)
        message = str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
        assert value not in message, new
        if field == "scope":
            assert "a source's scope is a team or an org scope" in message

    # Two sources may not share a name.
    (tmp_path / CONFIG_FILENAME).write_text(SOURCE_TOML + SOURCE_TOML)
    with pytest.raises(ConfigError, match="two sources share a name") as info:
        load_config(tmp_path)
    assert "standup" not in str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))


def test_a_source_connector_is_a_plain_type_name(tmp_path: Path) -> None:
    # The opt-out-only view marks a source by the connector "(removed)" or "(owner
    # replaced)", which no configured connector may hold.
    for connector in ["meetings", "slack", "fake", "my-connector_2"]:
        toml = SOURCE_TOML.replace('connector = "fake"', f'connector = "{connector}"')
        (tmp_path / CONFIG_FILENAME).write_text(toml)
        [source] = load_config(tmp_path).sources
        assert source.connector == connector
    for connector in ["(removed)", "(owner replaced)", "Meetings", "2fast", "", "a" * 41]:
        toml = SOURCE_TOML.replace('connector = "fake"', f'connector = "{connector}"')
        (tmp_path / CONFIG_FILENAME).write_text(toml)
        with pytest.raises(ConfigError, match=r"sources\.0\.connector: ") as info:
            load_config(tmp_path)
        message = str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
        if connector:
            told = connector in message
            assert not told, connector


def test_the_notifier_window_and_first_retry_are_bounded(tmp_path: Path) -> None:
    # Bounded so no delay the notifier computes from them overflows a timedelta.
    (tmp_path / CONFIG_FILENAME).write_text(
        "[notifier]\nretry_minutes = 1440\nwindow_hours = 168\n"
    )
    config = load_config(tmp_path)
    assert (config.notifier.retry_minutes, config.notifier.window_hours) == (1440, 168)
    for field, value in (("retry_minutes", "99991"), ("window_hours", "99992")):
        (tmp_path / CONFIG_FILENAME).write_text(f"[notifier]\n{field} = {value}\n")
        with pytest.raises(ConfigError, match=rf"notifier\.{field}: ") as info:
            load_config(tmp_path)
        assert value not in str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))


def test_build_roles_lives_in_core_and_the_harvester_still_exports_it() -> None:
    from hivewise_harvester.harvest import build_roles as old

    assert old is build_roles
    roles = build_roles(Config())
    assert set(roles.budgets) == {"extract", "redact", "screen"}
    # A fake role is uncapped.
    assert roles.budgets["extract"].limit is None


def test_the_slack_section_names_only_a_variable(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text("")
    assert load_config(tmp_path).slack is None
    (tmp_path / CONFIG_FILENAME).write_text("[slack]\n")
    slack = load_config(tmp_path).slack
    assert slack is not None and slack.bot_token_env == "HIVEWISE_SLACK_BOT_TOKEN"
    (tmp_path / CONFIG_FILENAME).write_text('[slack]\nbot_token_env = "TEAM_SLACK_TOKEN"\n')
    slack = load_config(tmp_path).slack
    assert slack is not None and slack.bot_token_env == "TEAM_SLACK_TOKEN"
    # A token written here by mistake is refused, and the refusal never quotes it.
    (tmp_path / CONFIG_FILENAME).write_text('[slack]\nbot_token = "xoxb-test-0000"\n')
    with pytest.raises(ConfigError) as info:
        load_config(tmp_path)
    told = "xoxb" in str(info.value)
    assert not told
    message = str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
    assert message.startswith(": slack.bot_token: ")


def test_slack_takes_the_apps_settings(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        '[slack]\napp = true\n[slack.channels]\nC0PLATFORM = "team:platform"\n'
    )
    slack = load_config(tmp_path).slack
    assert slack == SlackConfig(app=True, channels={"C0PLATFORM": "team:platform"})
    assert slack.signing_secret_env == "HIVEWISE_SLACK_SIGNING_SECRET"
    assert slack.command == "/kb"
    (tmp_path / CONFIG_FILENAME).write_text(
        '[slack]\nsigning_secret_env = "TEAM_SLACK_SIGNING"\ncommand = "/hive-wise_2"\n'
        '[slack.channels]\nC0PLATFORM = "team:platform"\nG0ORG = "org:acme"\n'
    )
    slack = load_config(tmp_path).slack
    assert slack is not None
    assert (slack.app, slack.signing_secret_env, slack.command) == (
        False,
        "TEAM_SLACK_SIGNING",
        "/hive-wise_2",
    )
    assert slack.channels == {"C0PLATFORM": "team:platform", "G0ORG": "org:acme"}
    (tmp_path / CONFIG_FILENAME).write_text("[slack]\n")
    slack = load_config(tmp_path).slack
    assert slack is not None and slack.app is False and slack.channels == {}
    # At most 64 channels are mapped; the message names no value.
    many = "".join(f'C{n:04d} = "team:platform"\n' for n in range(65))
    (tmp_path / CONFIG_FILENAME).write_text("[slack.channels]\n" + many)
    with pytest.raises(ConfigError) as info:
        load_config(tmp_path)
    told = "C0064" in str(info.value) or "team:platform" in str(info.value)
    assert not told
    assert (
        str(info.value)
        .removeprefix(str(tmp_path / CONFIG_FILENAME))
        .startswith(": slack.channels: ")
    )
    (tmp_path / CONFIG_FILENAME).write_text("[slack.channels]\n" + many.split("C0064")[0])
    slack = load_config(tmp_path).slack
    assert slack is not None and len(slack.channels) == 64


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ('command = "kb"', "[slack] command is not a slash command name"),
        ('command = "/kb\\n"', "[slack] command is not a slash command name"),
        ('command = "/KB"', "[slack] command is not a slash command name"),
        ('command = "/' + "k" * 32 + '"', "[slack] command is not a slash command name"),
        ('command = "/"', "[slack] command is not a slash command name"),
        (
            '[slack.channels]\nD0A1 = "team:platform"',
            "[slack.channels] names something that is not a channel id",
        ),
        (
            '[slack.channels]\n"C0PLATFORM\\n" = "team:platform"',
            "[slack.channels] names something that is not a channel id",
        ),
        (
            '[slack.channels]\nC0platform = "team:platform"',
            "[slack.channels] names something that is not a channel id",
        ),
        (
            '[slack.channels]\nC0PLATFORM = "person:p1"',
            "[slack.channels] maps a channel to something that is not a team or org scope",
        ),
        (
            '[slack.channels]\nC0PLATFORM = "platform"',
            "[slack.channels] maps a channel to something that is not a team or org scope",
        ),
        (
            '[slack.channels]\nC0PLATFORM = "team:' + "x" * 92 + '"',
            "[slack.channels] maps a channel to something that is not a team or org scope",
        ),
    ],
)
def test_a_malformed_slack_table_is_refused_naming_no_value(
    tmp_path: Path, table: str, message: str
) -> None:
    (tmp_path / CONFIG_FILENAME).write_text("[slack]\n" + table + "\n")
    with pytest.raises(ConfigError) as info:
        load_config(tmp_path)
    told = str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
    # The table's values, and each channel key: the setting's own name is not a value.
    pairs = [tomllib.loads(line).popitem() for line in table.split("\n") if "=" in line]
    values = [text.strip() for pair in pairs for text in pair if text != "command"]
    named = any(value in told for value in values)
    assert not named
    assert message in told


def test_the_slack_patterns_meet_their_hostile_input() -> None:  # ruling R7-1; no timing
    assert config_module.SLACK_CHANNEL_ID == r"^[CG][A-Z0-9]{1,20}$"
    assert re.fullmatch(config_module.SLACK_CHANNEL_ID, "C" + "A" * 100_000) is None
    assert re.fullmatch(config_module.SLACK_CHANNEL_ID, "C0PLATFORM") is not None
    assert re.fullmatch(config_module.SLACK_CHANNEL_ID, "C0PLATFORM\n") is None
    assert config_module._SLASH_COMMAND == r"^/[a-z0-9_-]{1,31}$"
    assert re.fullmatch(config_module._SLASH_COMMAND, "/" + "k" * 100_000) is None


def test_a_scope_of_96_characters_is_mapped(tmp_path: Path) -> None:
    scope = "team:" + "x" * 91
    (tmp_path / CONFIG_FILENAME).write_text(f'[slack.channels]\nC0PLATFORM = "{scope}"\n')
    slack = load_config(tmp_path).slack
    assert slack is not None and slack.channels == {"C0PLATFORM": scope}


EMAIL_TOML = '[notifier.email]\nhost = "smtp.example.test"\nsender = "kb@example.test"\n'


def test_the_email_section_validates(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(EMAIL_TOML)
    email = load_config(tmp_path).notifier.email
    assert email is not None
    assert (email.host, email.port, email.security) == ("smtp.example.test", 587, "starttls")
    assert (email.username, email.sender) == (None, "kb@example.test")
    assert (email.password_env, email.timeout_seconds) == ("HIVEWISE_SMTP_PASSWORD", 10)
    (tmp_path / CONFIG_FILENAME).write_text("[notifier]\n")
    assert load_config(tmp_path).notifier.email is None
    (tmp_path / CONFIG_FILENAME).write_text("")
    assert load_config(tmp_path).notifier.email is None

    def refused(toml: str) -> str:
        (tmp_path / CONFIG_FILENAME).write_text(toml)
        with pytest.raises(ConfigError, match=r"notifier\.email") as info:
            load_config(tmp_path)
        return str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))

    # No plain channel to a remote host, and no login over a plain one.
    message = refused(EMAIL_TOML + 'security = "none"\n')
    assert "security none is for a loopback host only" in message
    assert "smtp.example.test" not in message
    for host in ("localhost", "127.0.0.1", "::1"):
        local = EMAIL_TOML.replace("smtp.example.test", host) + 'security = "none"\nport = 25\n'
        (tmp_path / CONFIG_FILENAME).write_text(local)
        email = load_config(tmp_path).notifier.email
        assert email is not None and (email.host, email.security) == (host, "none")
        message = refused(local + 'username = "kb-user"\n')
        assert "no login without TLS" in message and "kb-user" not in message

    # The sender is one plain address, never a display name or a list.
    for sender in (
        "Hivewise <kb@example.test>",
        "kb@example.test, x@example.test",
        "kb",
        "=?utf-8?q?x=0D=0ABcc=3A_m=40evil=2Etest?=@example.test",
        "=?x?=@example.test",
        ".kb@example.test",
    ):
        message = refused(EMAIL_TOML.replace('"kb@example.test"', f'"{sender}"'))
        assert "sender is not an address" in message and sender not in message

    for line, value in (
        ("port = 65536\n", "65536"),
        ("timeout_seconds = 61\n", "61"),
        ('security = "ssl"\n', "ssl"),
    ):
        message = refused(EMAIL_TOML + line)
        assert value not in message
    assert "host" in refused(EMAIL_TOML.replace('"smtp.example.test"', '""'))

    # A username SMTP cannot send as ASCII is refused, and never quoted.
    message = refused(EMAIL_TOML + 'username = "kb-usér"\n')
    told = "kb-us" in message
    assert not told
    assert "username is not ASCII" in message

    # A password written here by mistake is refused, and the refusal never quotes it.
    message = refused(EMAIL_TOML + 'password = "pw-synthetic"\n')
    told = "pw-synthetic" in message
    assert not told
    assert message.startswith(": notifier.email.password: ")


def test_transports_need_their_sections(tmp_path: Path) -> None:
    def loaded(toml: str) -> Config:
        (tmp_path / CONFIG_FILENAME).write_text(toml)
        return load_config(tmp_path)

    def refused(toml: str) -> str:
        with pytest.raises(ConfigError) as info:
            loaded(toml)
        return str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))

    assert loaded("").notifier.transports == []
    assert loaded("[slack]\n" + EMAIL_TOML).notifier.transports == []

    assert "[notifier] transports names slack without [slack]" in refused(
        '[notifier]\ntransports = ["slack"]\n'
    )
    assert loaded('[slack]\n[notifier]\ntransports = ["slack"]\n').notifier.transports == ["slack"]
    assert "[notifier] transports names email without [notifier.email]" in refused(
        '[slack]\n[notifier]\ntransports = ["email"]\n'
    )
    both = loaded('[slack]\n[notifier]\ntransports = ["email", "slack"]\n' + EMAIL_TOML)
    assert both.notifier.transports == ["email", "slack"]

    message = refused('[slack]\n[notifier]\ntransports = ["slack", "slack"]\n')
    assert message.startswith(": notifier.transports: ") and "a transport is named twice" in message
    assert refused('[notifier]\ntransports = ["sms"]\n').startswith(": notifier.transports.0: ")


def test_the_fallback_section_names_team_and_org_scopes_only(tmp_path: Path) -> None:
    def loaded(toml: str) -> Config:
        (tmp_path / CONFIG_FILENAME).write_text(toml)
        return load_config(tmp_path)

    def refused(toml: str) -> str:
        with pytest.raises(ConfigError) as info:
            loaded(toml)
        return str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))

    assert Config().fallback is None
    assert loaded("").fallback is None
    toml = '[fallback]\ndir = "plain"\nscopes = ["team:platform", "org:acme"]\n'
    fallback = loaded(toml).fallback
    assert fallback == FallbackConfig(dir="plain", scopes=["team:platform", "org:acme"])
    assert fallback is not None and fallback.every_minutes == 60

    assert refused('[fallback]\ndir = "plain"\nscopes = []\n').startswith(": fallback.scopes: ")
    # A person scope, a scope with a trailing newline or a zero-width space, and no scope at
    # all are refused with one fixed message that quotes none of them.
    for scope in ("person:p1", "team:platform\\n", "team:platform\\u200b", "platform"):
        message = refused(f'[fallback]\ndir = "plain"\nscopes = ["org:acme", "{scope}"]\n')
        told = any(word in message for word in ("p1", "platform"))
        assert not told
        assert message == (
            ": fallback.scopes: Value error, "
            "[fallback] scopes names something that is not a team or org scope"
        )
    message = refused('[fallback]\ndir = "plain"\nscopes = ["org:acme"]\nevery_minutes = 0\n')
    assert message.startswith(": fallback.every_minutes: ")
    assert refused('[fallback]\ndir = ""\nscopes = ["org:acme"]\n').startswith(": fallback.dir: ")
    assert refused('[fallback]\ndir = "plain"\n').startswith(": fallback.scopes: ")
