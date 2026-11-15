"""Hivewise Postgres adapter package."""

from __future__ import annotations

import os

from hivewise_core.config import Config, build_embedder
from hivewise_core.errors import ConfigError
from hivewise_postgres.store import PgStore

__all__ = ["PgStore", "open_pg_store"]


def open_pg_store(config: Config) -> PgStore:
    """The team store kb.toml names: a PgStore on the DSN in the environment variable
    `[store] dsn_env` names, embedding with `[models.embed]` and running as `[store] app_role`.

    The one open rule for the kb CLI and kb server. A missing or empty variable is a
    ConfigError naming the variable, never a value: psycopg.connect("") would fall back to
    libpq's defaults, another database.
    """
    dsn = os.environ.get(config.store.dsn_env)
    if not dsn:
        raise ConfigError(f"{config.store.dsn_env} is not set")
    return PgStore(dsn, build_embedder(config.models.embed), app_role=config.store.app_role)
