"""kb.toml: the one config file for a Hivewise installation."""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from hivewise_core.classify import ClassifyRole
from hivewise_core.errors import ConfigError
from hivewise_core.identities import header_address
from hivewise_core.models import (
    ANTHROPIC_BASE_URL,
    AnthropicCompleter,
    Completer,
    Embedder,
    FakeEmbedder,
    OfflineCompleter,
    OpenAICompatibleCompleter,
    OpenAICompatibleEmbedder,
    TokenBudget,
)
from hivewise_core.privacy.pipeline import Roles
from hivewise_core.schema import Scope
from hivewise_core.trust import DEFAULT_SOURCE_AUTHORITY

CONFIG_FILENAME = "kb.toml"


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StoreConfig(_Section):
    """Where items are kept: this person's own SQLite file or git store, or the team's
    Postgres store. For SQLite `path` names the file, for git the store's directory.

    The DSN is never written here: `dsn_env` names the environment variable holding it.
    `app_role` names the Postgres role the store runs as: one per deployment when several
    share a cluster, each with its own non-superuser login (see `grant_app_role`).
    """

    adapter: Literal["sqlite", "postgres", "git"] = "sqlite"
    path: str = "kb.sqlite"
    dsn_env: str = "HIVEWISE_PG_DSN"
    app_role: str = Field(default="hivewise_app", pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    # The variable `kb import --restore` reads the KB secret from (user decision U-1).
    secret_env: str = "HIVEWISE_KB_SECRET"
    # The git store's remote: a directory, absolute or relative to the kb directory; never a
    # URL or an scp-style host:path.
    remote: str | None = None

    @model_validator(mode="after")
    def _remote_is_a_git_directory(self) -> StoreConfig:
        """A remote needs the git adapter and is one line naming a directory: printable (no
        control character: a NUL is a path no system call takes), no `://`, and no `:` before
        its first `/` (git reads `host:path` as scp-style SSH). Each message is a fixed phrase;
        the value is never named."""
        remote = self.remote
        if remote is None:
            return self
        if self.adapter != "git":
            raise ValueError('[store] remote needs adapter = "git"')
        one_line = len(remote.splitlines()) == 1 and remote.strip() != ""
        scp_style = ":" in remote.split("/", 1)[0]
        if not one_line or not remote.isprintable() or "://" in remote or scp_style:
            raise ValueError("[store] remote is a directory, never a URL")
        return self

    @field_validator("app_role")
    @classmethod
    def _not_a_server_role(cls, value: str) -> str:
        """A pg_ name is reserved for the server's own roles. Pydantic's default regex engine
        has no look-around, so the refusal cannot live in the pattern. The message names no
        value."""
        if value.startswith("pg_"):
            raise ValueError("a role name may not start with pg_")
        return value


class EmbedConfig(_Section):
    provider: Literal["fake", "openai"] = "fake"
    model: str = "fake-hash-v1"
    dimension: int = Field(default=64, ge=2)
    base_url: str = "http://localhost:11434/v1"
    api_key_env: str = "HIVEWISE_EMBED_API_KEY"


# A completion role's default server: a local Ollama. `kb init` writes it into every role.
DEFAULT_ROLE_BASE_URL = "http://localhost:11434/v1"


class RoleConfig(_Section):
    """One completion role: extract, redact, screen, classify or answer.

    An "anthropic" role talks to Anthropic's API unless it names another `base_url`: the
    local default, written out by `kb init` or not, counts as unset, since posting the key
    there would send it over plain HTTP to whatever listens on the port.
    """

    provider: Literal["fake", "openai", "anthropic"] = "fake"
    model: str = "offline-rules-v1"
    base_url: str = DEFAULT_ROLE_BASE_URL
    api_key_env: str = "HIVEWISE_MODEL_API_KEY"
    max_output_tokens: int = Field(default=2048, ge=64)

    @model_validator(mode="after")
    def _anthropic_base_url(self) -> RoleConfig:
        unset = "base_url" not in self.model_fields_set or self.base_url == DEFAULT_ROLE_BASE_URL
        if self.provider == "anthropic" and unset:
            self.base_url = ANTHROPIC_BASE_URL
        return self


class ModelsConfig(_Section):
    embed: EmbedConfig = Field(default_factory=EmbedConfig)
    extract: RoleConfig = Field(default_factory=RoleConfig)
    redact: RoleConfig = Field(default_factory=RoleConfig)
    screen: RoleConfig = Field(default_factory=RoleConfig)
    classify: RoleConfig = Field(default_factory=RoleConfig)
    answer: RoleConfig = Field(default_factory=RoleConfig)


class SoloConfig(_Section):
    person_id: str = "solo"
    display_name: str = "Me"
    harvester_id: str = "kb-cli"
    scope: str = "person:solo"
    device_label: str = "kb-cli"


class BudgetConfig(_Section):
    """Tokens each completion role may spend in one harvest run.

    A document that starts within budget is finished, so a run can overspend by one
    document; a "fake" role is never capped (R40). Screen reads every chunk, as extract
    does, so it gets the same default. Classify is spent when `kb review accept` or
    `kb add` ingests, with a fresh allowance each run; a call that starts within budget
    finishes. Once it is spent, ingest stops: the item in flight and the rest stay approved
    and pending write until a later `kb review accept` writes them. Answer runs at serving
    time and has no budget.
    """

    extract: int = Field(default=200_000, ge=0)
    redact: int = Field(default=50_000, ge=0)
    screen: int = Field(default=200_000, ge=0)
    classify: int = Field(default=200_000, ge=0)


SessionCli = Literal["claude", "codex", "copilot", "opencode"]


class SessionsConfig(_Section):
    enabled: bool = True
    # The CLIs whose sessions are harvested, each opt-in (D11). The default is the two an
    # M2a kb.toml harvested, so one without this key harvests nothing new; `kb init` writes
    # all four.
    clis: list[SessionCli] = ["claude", "codex"]
    claude_projects_dir: str = "~/.claude/projects"
    codex_sessions_dir: str = "~/.codex/sessions"
    copilot_state_dir: str = "~/.copilot/session-state"
    opencode_db: str = "~/.local/share/opencode/opencode.db"
    session_browser_dir: str = "~/.session-browser"
    settle_hours: int = Field(default=2, ge=0)
    facet_grace_hours: int = Field(default=48, ge=0)


class MemoryConfig(_Section):
    enabled: bool = True
    roots: list[str] = ["~/.claude/projects/*/memory"]


class HarvestConfig(_Section):
    chunk_chars: int = Field(default=6000, ge=500)
    low_confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    review_expiry_days: int = Field(default=14, ge=1)
    budget_tokens: BudgetConfig = Field(default_factory=BudgetConfig)
    sessions: SessionsConfig = Field(default_factory=SessionsConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)


class IngestSettings(_Section):
    """How ingest compares an approved item with the items already kept, how many distinct
    people's human "wrong" votes contest an item (`contested_threshold`), and the trust a
    written item starts at, by its first source's type (`source_authority`)."""

    shortlist_k: int = Field(default=10, ge=1)
    contested_threshold: int = Field(default=3, ge=1)
    source_authority: dict[str, float] = Field(
        default_factory=lambda: dict(DEFAULT_SOURCE_AUTHORITY)
    )

    @field_validator("source_authority")
    @classmethod
    def _authority_in_range(cls, value: dict[str, float]) -> dict[str, float]:
        """Each authority within [0, 1], laid over the defaults: a partial table overrides
        only the types it names. The message names no value or type."""
        if not all(0.0 <= authority <= 1.0 for authority in value.values()):
            raise ValueError("every source authority must be between 0 and 1")
        return {**DEFAULT_SOURCE_AUTHORITY, **value}


class QuestionsConfig(_Section):
    """Open questions: the days one waits with its expert before it goes to the next
    (`escalate_days`), and the match confidence at or above which a question closes with no
    confirmation (`auto_close_confidence`; off when unset)."""

    escalate_days: int = Field(default=3, ge=1)
    auto_close_confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class PrivacyConfig(_Section):
    blocklist: list[str] = []


class TeamConfig(_Section):
    """The team server this member pushes to (unset is solo mode), and the scope `kb ask`
    opens a question in when `--scope` is not given (`default_scope`)."""

    server_url: str | None = None
    default_scope: str | None = None

    @field_validator("default_scope")
    @classmethod
    def _a_scope(cls, value: str | None) -> str | None:
        """A scope `Scope.parse` accepts. The message names no value."""
        if value is None:
            return None
        try:
            Scope.parse(value)
        except ValueError:
            raise ValueError("default_scope is not a scope") from None
        return value


class OidcConfig(_Section):
    """The OIDC issuer `kb server` signs people in with.

    The client secret is never written here: `client_secret_env` names the environment
    variable holding it. `audience` is the API audience of access tokens presented as
    bearers, the client id when unset; an id token's audience is always the client id.
    """

    issuer: str
    client_id: str
    client_secret_env: str = "HIVEWISE_OIDC_CLIENT_SECRET"
    scopes: list[str] = ["openid", "email", "profile"]
    audience: str | None = None
    algorithms: list[str] = ["RS256", "ES256"]


class ServerConfig(_Section):
    """`kb server`: where it listens, its public URL, and who is an admin at sign-in.

    The session secret is never written here: `session_secret_env` names the environment
    variable holding it. Only a verified email listed in `admin_emails` makes an admin.
    """

    public_url: str
    host: str = "127.0.0.1"
    port: int = Field(default=8787, ge=1, le=65535)
    session_secret_env: str = "HIVEWISE_SESSION_SECRET"
    session_hours: int = Field(default=12, ge=1)
    obo_minutes: int = Field(default=60, ge=1)
    admin_emails: list[str] = []


class SourceConfig(_Section):
    """A team source (`[[sources]]`): what a connector of type `connector` reads, the one
    scope its candidates are written in, and who owns it and may review it.

    Nothing is fetched until `owner` opts it in on the server. `options` is what the
    connector type needs to find the source (a channel id, a folder), never a secret: a
    connector reads a credential only from an environment variable an option names.
    """

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    # A plain type name, so never the "(removed)" or "(owner replaced)" the opt-out-only
    # view of a source shows.
    connector: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    scope: str
    owner: str = Field(min_length=1)
    delegate: str | None = None
    every_minutes: int = Field(default=60, ge=5)
    excerpts: bool = True
    options: dict[str, str] = Field(default_factory=dict, max_length=16)

    @field_validator("scope")
    @classmethod
    def _a_team_or_org_scope(cls, value: str) -> str:
        """One team or org scope. The message names no value."""
        if not _a_team_or_org(value):
            raise ValueError("a source's scope is a team or an org scope")
        return value


class WorkerConfig(_Section):
    """`kb worker`: whether it runs the server's sweeps, harvests and deliveries instead of
    the requests, how often it ticks, and how many documents a source's run takes."""

    enabled: bool = False
    tick_seconds: int = Field(default=30, ge=1)
    batch_documents: int = Field(default=5, ge=1, le=50)


class FallbackConfig(_Section):
    """`[fallback]`: where `kb worker` writes the plain-file export, for which scopes, how often.

    `dir` is relative to the server's directory unless absolute. Every scope `scopes` lists
    lands in one tree, which agents read in place as the OS user that owns it, so every agent
    able to read the export reads all of them: list only scopes every such agent may read
    (decision 17, ruling M5b-R4-1b). Each entry is one team or org scope `Scope.parse`
    accepts, so the export is only ever asked for canonical scope strings. A regeneration
    interrupted mid-swap (SIGTERM) leaves a tree beside the export, which the next
    regeneration removes."""

    dir: str = Field(min_length=1)
    scopes: list[str] = Field(min_length=1)  # each a team or an org scope
    every_minutes: int = Field(default=60, ge=1)

    @field_validator("scopes")
    @classmethod
    def _team_or_org_scopes(cls, value: list[str]) -> list[str]:
        """Each entry one team or org scope. The message names no value."""
        if not all(_a_team_or_org(scope) for scope in value):
            raise ValueError("[fallback] scopes names something that is not a team or org scope")
        return value


# The hosts a plain SMTP channel may reach: this machine only.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class EmailConfig(_Section):
    """The mail server the email transport sends through (`[notifier.email]`).

    The password is never written here: `password_env` names the environment variable
    holding it, read only when `username` is set. `security` is how the channel is
    encrypted: `starttls` upgrades a plain connection, `tls` opens an encrypted one, and
    `none` is for a relay on this machine only, with no login. `sender` is one plain
    address, the `From` of every email.
    """

    host: str = Field(min_length=1)
    port: int = Field(default=587, ge=1, le=65535)
    security: Literal["starttls", "tls", "none"] = "starttls"
    username: str | None = None
    password_env: str = "HIVEWISE_SMTP_PASSWORD"
    sender: str
    timeout_seconds: int = Field(default=10, ge=1, le=60)

    @field_validator("sender")
    @classmethod
    def _one_plain_address(cls, value: str) -> str:
        """One plain address a header carries as it is. The message names no value."""
        if not header_address(value):
            raise ValueError("sender is not an address")
        return value

    @field_validator("username")
    @classmethod
    def _an_ascii_username(cls, value: str | None) -> str | None:
        """ASCII, as SMTP's login sends it. The message names no value."""
        if value is not None and not value.isascii():
            raise ValueError("username is not ASCII")
        return value

    @model_validator(mode="after")
    def _credentials_only_over_tls(self) -> EmailConfig:
        """No plain channel off this machine, and no login over a plain channel. The
        messages name no value."""
        if self.security == "none":
            if self.host not in _LOOPBACK_HOSTS:
                raise ValueError("security none is for a loopback host only")
            if self.username is not None:
                raise ValueError("no login without TLS")
        return self


class NotifierConfig(_Section):
    """The notifier: at most `max_per_recipient` direct messages to one person in any
    `window_hours`, and a failed send retried from `retry_minutes`, doubling, at most
    `max_attempts` times. The window is at most a week and the first retry at most a
    day, so no delay the notifier computes from them overflows. `email` is the mail server
    the email transport sends through; unset, no email is sent. `transports` names the
    transports the notifier sends through, tried in that order, each at most once; empty,
    the default, nothing is enqueued or sent."""

    max_per_recipient: int = Field(default=5, ge=1)
    window_hours: int = Field(default=24, ge=1, le=168)
    retry_minutes: int = Field(default=5, ge=1, le=1440)
    max_attempts: int = Field(default=8, ge=1)
    email: EmailConfig | None = None
    transports: list[Literal["slack", "email"]] = Field(default_factory=list)

    @field_validator("transports")
    @classmethod
    def _each_transport_once(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("a transport is named twice")
        return value


# A Slack channel id `[slack.channels]` may map: a public ("C") or private ("G") channel,
# never a direct message. Used with `re.fullmatch`; linear (no nested quantifier).
SLACK_CHANNEL_ID = r"^[CG][A-Z0-9]{1,20}$"
# A slash command's name, as `[slack] command` names it. Used with `re.fullmatch`.
_SLASH_COMMAND = r"^/[a-z0-9_-]{1,31}$"
_MAX_MAPPED_CHANNELS = 64
_MAX_CHANNEL_SCOPE = 96


class SlackConfig(_Section):
    """The Slack workspace: its bot token and the app's signing secret are never written
    here, `bot_token_env` and `signing_secret_env` name the environment variables holding
    them. Slack's API host is a constant, never config, so no kb.toml can send the token
    elsewhere.

    `app` turns on the Slack app (its routes and the notifier's buttons). `command` is the
    app's slash command. `channels` maps a channel id to the one team or org scope a reply
    in that channel may be shared in; a channel left out is always answered privately."""

    bot_token_env: str = "HIVEWISE_SLACK_BOT_TOKEN"
    app: bool = False
    signing_secret_env: str = "HIVEWISE_SLACK_SIGNING_SECRET"
    command: str = "/kb"
    channels: dict[str, str] = Field(default_factory=dict, max_length=_MAX_MAPPED_CHANNELS)

    @field_validator("command")
    @classmethod
    def _a_slash_command(cls, value: str) -> str:
        """A slash command's name, in full. The message names no value."""
        if re.fullmatch(_SLASH_COMMAND, value) is None:
            raise ValueError("[slack] command is not a slash command name")
        return value

    @field_validator("channels")
    @classmethod
    def _channels_to_team_or_org_scopes(cls, value: dict[str, str]) -> dict[str, str]:
        """Each key a channel id and each value one team or org scope, at most
        `_MAX_CHANNEL_SCOPE` characters. The messages name no value."""
        for channel, scope in value.items():
            if re.fullmatch(SLACK_CHANNEL_ID, channel) is None:
                raise ValueError("[slack.channels] names something that is not a channel id")
            if len(scope) > _MAX_CHANNEL_SCOPE or not _a_team_or_org(scope):
                raise ValueError(
                    "[slack.channels] maps a channel to something that is not a team or org scope"
                )
        return value


def _a_team_or_org(value: str) -> bool:
    """Whether `value` is one team or org scope."""
    try:
        scope = Scope.parse(value)
    except ValueError:
        return False
    return scope.kind in ("team", "org")


class Config(_Section):
    store: StoreConfig = Field(default_factory=StoreConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    solo: SoloConfig = Field(default_factory=SoloConfig)
    # Defaulted so an M1 kb.toml without these sections still loads.
    harvest: HarvestConfig = Field(default_factory=HarvestConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    ingest: IngestSettings = Field(default_factory=IngestSettings)
    team: TeamConfig = Field(default_factory=TeamConfig)
    questions: QuestionsConfig = Field(default_factory=QuestionsConfig)
    # Only a server's kb.toml, written by hand, has these.
    server: ServerConfig | None = None
    oidc: OidcConfig | None = None
    sources: list[SourceConfig] = Field(default_factory=list)
    worker: WorkerConfig = Field(default_factory=WorkerConfig)
    notifier: NotifierConfig = Field(default_factory=NotifierConfig)
    slack: SlackConfig | None = None
    fallback: FallbackConfig | None = None

    @model_validator(mode="after")
    def _source_names_unique(self) -> Config:
        """Each source has its own name. The message names no value."""
        names = [source.name for source in self.sources]
        if len(names) != len(set(names)):
            raise ValueError("two sources share a name")
        return self

    @model_validator(mode="after")
    def _transports_have_their_sections(self) -> Config:
        """Each transport `[notifier] transports` names has its section. The message names
        sections only."""
        missing = missing_transport_section(self)
        if missing is not None:
            raise ValueError(missing)
        return self


def missing_transport_section(config: Config) -> str | None:
    """Why a transport `[notifier] transports` names cannot be built from `config`, naming
    sections only: the first named without its section. None when each has its own."""
    for name in config.notifier.transports:
        if name == "slack" and config.slack is None:
            return "[notifier] transports names slack without [slack]"
        if name == "email" and config.notifier.email is None:
            return "[notifier] transports names email without [notifier.email]"
    return None


# The store `kb init --adapter` writes into kb.toml: each adapter's `path`.
_INIT_STORE_PATHS: dict[str, str] = {"sqlite": "kb.sqlite", "git": "kb-store"}


def toml_string(value: str) -> str:
    """`value` as a TOML basic string: a backslash and a quote escaped, and every control
    character TOML refuses raw (U+0000 to U+001F but tab, and U+007F) as a `\\u` escape."""
    escaped = "".join(
        "\\\\"
        if char == "\\"
        else '\\"'
        if char == '"'
        else f"\\u{ord(char):04x}"
        if (ord(char) < 0x20 and char != "\t") or ord(char) == 0x7F
        else char
        for char in value
    )
    return f'"{escaped}"'


def default_config_toml(
    adapter: Literal["sqlite", "git"] = "sqlite", *, remote: str | None = None
) -> str:
    """The kb.toml `kb init` writes. For `"git"` only the `[store]` `adapter` and `path`
    lines differ: the git store is the directory `kb-store`. A `remote` is written as given,
    a TOML basic string, as `[store] remote`; with none there is no such line."""
    remote_line = "" if remote is None else f"remote = {toml_string(remote)}\n"
    return (
        "# Hivewise configuration. See docs/superpowers/specs for what each role does.\n"
        "[store]\n"
        f'adapter = "{adapter}"\n'
        f'path = "{_INIT_STORE_PATHS[adapter]}"\n'
        + remote_line
        + 'dsn_env = "HIVEWISE_PG_DSN"  # environment variable holding the Postgres DSN when '
        'adapter = "postgres"\n'
        'app_role = "hivewise_app"  # one role per deployment when several share a Postgres '
        "cluster\n"
        'secret_env = "HIVEWISE_KB_SECRET"  # variable kb import --restore reads the KB secret '
        "from\n"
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
        "# The completion roles. A key is read only from the environment variable\n"
        "# api_key_env names; never write a key in this file.\n"
        + _role_toml("extract", "Turns redacted session and memory text into candidate items.")
        + _role_toml("redact", "Masks personal details the deterministic rules miss.")
        + _role_toml("screen", "Flags text that tries to give the model instructions.")
        + _role_toml("classify", "Labels an approved item against each similar item already kept.")
        + _role_toml("answer", "Answers kb_answer questions from the retrieved items; no budget.")
        + "[solo]\n"
        'person_id = "solo"\n'
        'display_name = "Me"\n'
        'harvester_id = "kb-cli"\n'
        'scope = "person:solo"\n'
        'device_label = "kb-cli"  # names this device\'s signing key in `kb key list`\n'
        "\n"
        "[harvest]\n"
        "chunk_chars = 6000  # most characters of source text per model call (at least 500)\n"
        "low_confidence = 0.5  # candidates below this extraction confidence get flagged\n"
        "review_expiry_days = 14  # unreviewed candidates expire after this many days\n"
        "\n"
        "[harvest.budget_tokens]\n"
        "# Tokens each role may spend in one `kb harvest` run. A document that starts within\n"
        '# budget is finished, so a run may overspend by one document. A "fake" role is free\n'
        "# and never capped.\n"
        "extract = 200000  # extract role; when spent, the run stops and resumes next time\n"
        "redact = 50000  # redact role; when spent, candidates are flagged redaction_unverified\n"
        "screen = 200000  # screen role; reads every chunk, as extract does; when spent, the run\n"
        "# stops and resumes next time\n"
        "classify = 200000  # classify role, per `kb review accept` or `kb add` run, and a call\n"
        "# that starts within budget finishes; when spent, the item in flight and the rest stay\n"
        "# approved and pending write until a later accept writes them\n"
        "\n"
        "[harvest.sessions]\n"
        "enabled = true  # harvest the sessions of the CLIs below\n"
        "# Claude Code, Codex, Copilot CLI and OpenCode; drop one to stop harvesting it. Without\n"
        '# this line only "claude" and "codex" are harvested, as before Copilot and OpenCode.\n'
        'clis = ["claude", "codex", "copilot", "opencode"]\n'
        'claude_projects_dir = "~/.claude/projects"  # where Claude Code keeps transcripts\n'
        'codex_sessions_dir = "~/.codex/sessions"  # where Codex keeps rollouts\n'
        'copilot_state_dir = "~/.copilot/session-state"  # where Copilot CLI keeps sessions\n'
        "# OpenCode's database, opened read-only; absent means no OpenCode sessions\n"
        'opencode_db = "~/.local/share/opencode/opencode.db"\n'
        'session_browser_dir = "~/.session-browser"  # session-browser facets, used when present\n'
        "settle_hours = 2  # a transcript modified within this many hours waits\n"
        "facet_grace_hours = 48  # hours to wait for a session's facet before parsing it natively\n"
        "\n"
        "[harvest.memory]\n"
        "enabled = true  # harvest agent memory files\n"
        "# Glob patterns of memory directories (a pattern ending in .md matches files directly).\n"
        'roots = ["~/.claude/projects/*/memory"]\n'
        "\n"
        "[ingest]\n"
        "shortlist_k = 10  # similar items each approved item is classified against (at least 1)\n"
        '# Distinct people whose "wrong" votes make an item contested (at least 1). An\n'
        "# agent's vote moves trust and never counts toward it.\n"
        "contested_threshold = 3\n"
        "\n"
        "[ingest.source_authority]\n"
        "# The trust, from 0 to 1, an item starts at by the type of its first source. A type\n"
        "# left out keeps the value shown here, and a type no line names starts at 0.5.\n"
        "session = 0.5  # agent sessions\n"
        "memory = 0.5  # agent memory files\n"
        "manual = 0.6  # kb add and the kb_add tool\n"
        "meeting = 0.7  # meeting transcripts\n"
        "slack = 0.4  # Slack messages\n"
        "ruling = 0.9  # a topic owner's kb rule\n"
        "\n"
        "[questions]\n"
        "escalate_days = 3  # days an open question waits before it goes to the next expert "
        "(at least 1)\n"
        "# auto_close_confidence = 0.9  # close a question with no confirmation when a match "
        "is this sure; off when unset\n"
        "\n"
        "[privacy]\n"
        "blocklist = []  # names and words always redacted, whole word, any case\n"
        "\n"
        "[team]\n"
        '# server_url = "https://kb.example.com"  # set to push to a team server\n'
        '# default_scope = "team:platform"  # the scope kb ask opens a question in when '
        "--scope is not given\n"
    )


def _role_toml(role: str, purpose: str) -> str:
    return (
        f"[models.{role}]\n"
        f"# {purpose}\n"
        'provider = "fake"  # "fake" = offline rules, "openai" = any OpenAI-compatible server,\n'
        '# "anthropic" = Anthropic\'s Messages API, at api.anthropic.com unless base_url names\n'
        "# another server than this default\n"
        'model = "offline-rules-v1"  # model name sent to the server\n'
        f'base_url = "{DEFAULT_ROLE_BASE_URL}"  # the server\'s base URL\n'
        'api_key_env = "HIVEWISE_MODEL_API_KEY"  # environment variable holding the key\n'
        "max_output_tokens = 2048  # longest answer the model may write (at least 64)\n"
        "\n"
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


def build_completer(config: RoleConfig) -> Completer:
    if config.provider == "fake":
        return OfflineCompleter()
    if config.provider == "anthropic":
        return AnthropicCompleter(
            base_url=config.base_url,
            model=config.model,
            api_key=os.environ.get(config.api_key_env),
            max_output_tokens=config.max_output_tokens,
        )
    return OpenAICompatibleCompleter(
        base_url=config.base_url,
        model=config.model,
        api_key=os.environ.get(config.api_key_env),
        max_output_tokens=config.max_output_tokens,
    )


def build_classifier(config: Config) -> ClassifyRole:
    """The `classify` role with a fresh budget from [harvest.budget_tokens].

    A "fake" role runs the offline rules, which cost nothing, so its budget is unlimited;
    its spend is still counted (R40).
    """
    role = config.models.classify
    limit = None if role.provider == "fake" else config.harvest.budget_tokens.classify
    return ClassifyRole(build_completer(role), TokenBudget("classify", limit))


def build_roles(config: Config) -> Roles:
    """A completer for each model role, each with a fresh budget from [harvest.budget_tokens].

    A role whose provider is "fake" runs the offline rules, which cost nothing, so its
    budget is unlimited; its spend is still counted and reported (R40).
    """
    models, limits = config.models, config.harvest.budget_tokens
    settings = {"extract": models.extract, "redact": models.redact, "screen": models.screen}
    allowed = {"extract": limits.extract, "redact": limits.redact, "screen": limits.screen}
    return Roles(
        extract=build_completer(models.extract),
        redact=build_completer(models.redact),
        screen=build_completer(models.screen),
        budgets={
            role: TokenBudget(role, None if role_config.provider == "fake" else allowed[role])
            for role, role_config in settings.items()
        },
    )


def build_answerer(config: Config) -> Completer:
    """The `answer` role's completer. It runs at serving time and has no budget."""
    return build_completer(config.models.answer)
